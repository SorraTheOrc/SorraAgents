#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MYB49C0L0086ZF8
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Generate a standup meeting report from the Herdr selection list.

Outputs a concise, human-readable standup report suitable for a 2-minute read.
Focuses on user-experience impact rather than technical details.

The script is the DETERMINISTIC DATA LAYER, not the narrative author
(epic SA-0MW6ER1NX0094QCG). ``--json`` emits one structured item array per
report section (``yesterday_items``, ``today_critical_items``,
``today_additional_items``, ``regressions_items``) plus ``blockers_tts``,
``project_name`` and ``window``. The INVOKING AGENT then clusters each
section's items into free-form categories chosen at report time and renders
one spoken paragraph per category, one sentence per item — see
``skill/standup/SKILL.md`` for that rendering contract.

Every item carries an ``impact`` field: the sentence from the item's
explicit ``## Impact`` section, describing the user-experience impact of the
change. A missing or malformed ``## Impact`` section yields an empty
``impact`` field (never an error), and renderers fall back to the
``Title — user story`` phrasing taken from the item description. Multi-
sentence Impact paragraphs are trimmed to their first sentence so the
~2-minute read budget holds. Rendered and spoken lines never carry work item
ids, backticks or underscores.

The same rules apply to this script's own markdown rendering
(``format_report``), which is the deterministic FALLBACK used by scheduled,
non-agent runs: it emits one impact-first line per item under the fixed
section headings.

The Herdr selection list is the SOLE ranking path (WL-0MTK1ILM2009QYB2):
  fetcher.ts:fetchNextItems → smart-selection.ts:selectWorkItems
  → grouping.ts:regroupWorkItems
Mirrored here via wl CLI (wl next -n N + mandatory wl list subsets)
so the report head matches downtime dispatcher's head by construction.

Default time window: 24 hours starting at 06:00 the previous day
(calendar day). Override with --startTime and --duration.

Usage:
    python3 generate_standup.py [--json] [--verbose] [--output-path <path>]
                                [--count N] [--startTime <ISO>]
                                [--duration <hours>] [--worklog-dir <path>]
                                [--no-sync] [--no-commit]
                                [--commit-report <path>]

Flags:
    --json           Output raw JSON data instead of the formatted report
                     (streamed to stdout unless --output-path is given). This
                     is the agent-rendering contract: each section's items
                     with title, status, priority and the ``impact`` field
                     (empty when the item has no ``## Impact`` section).
    --verbose        Include extra detail (priority, status, stage) in output
    --output-path    Write the report to a file (default: ./standups/YYYY_MM_DD.md)
                     Relative to project root (worklog parent when --worklog-dir
                     / WL_WORKLOG_DIR is set, otherwise cwd); directory is created
                     if missing. Overrides the default for either output format;
                     with --json the raw JSON is written to the given path.
    --count N        Herdr browse window (default: from herdr config or 20)
    --startTime STR  Window start (ISO8601, e.g. 2026-09-03T06:00:00 or 2026-09-03 06:00)
    --duration H     Window duration in hours (default 24)
    --worklog-dir P  Explicit path to .worklog directory (e.g. /path/to/project/.worklog).
                     Bypasses cwd-based resolution. Also honored via WL_WORKLOG_DIR
                     env var; the value is forwarded to every wl invocation as
                     --worklog-dir <path>.
    --no-sync        Skip the initial `wl sync` (offline/deterministic runs and
                     tests). By default the worklog is synced first, non-fatally.
    --no-commit      Skip the git commit + push of the report file just written
                     (offline/deterministic runs and tests). By default the
                     report file is committed and the current branch pushed,
                     non-fatally; ``main``/``master`` are committed locally but
                     never pushed.
    --commit-report <path>
                     Persist an already-written report file (the agent-clustered
                     rendering path) with the shared commit helper and exit 0.
                     Never hand-roll `git add` / `git commit`: this helper rolls
                     back on failure and, on the main checkout's `dev`, commits
                     through a temporary linked worktree so the main checkout is
                     never left dirty.

The script runs `wl sync` (lock-aware, non-fatal) before its first `wl next`
/ `wl list` fetch so the Herdr selection list reflects the shared remote
state.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make the shared skill helpers importable when this file is launched as a
# script from any cwd (sys.path[0] is the script directory, not the skills root).
_SKILLS_ROOT = Path(__file__).resolve().parents[2]
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from import_guard import guard_shared_import

try:
    from shared.git_sandbox import git_env_for_repo
    from shared.main_checkout_guard import (
        PROTECTED_BRANCH,
        main_checkout_dev_commit_refusal,
    )
    from shared.worklog_sync import sync_worklog
except ModuleNotFoundError as _missing_shared:  # pragma: no cover
    guard_shared_import(_missing_shared.name)

# Re-use the shared project-name resolver (merged via SA-0MUMHH4BB000WEM9)
from shared.project_name import resolve_project_name

DEFAULT_BROWSE_COUNT = 20
HERDR_CONFIG_PATH = Path.home() / ".config" / "herdr" / "worklog-plugin.json"
DEFAULT_WINDOW_HOURS = 24
DEFAULT_WINDOW_START_HOUR = 6  # 06:00 local
# Worklog directory: resolved from --worklog-dir flag or WL_WORKLOG_DIR env var.
# This ensures cwd-independent operation when launched from outside the project root.
# Evaluated at import time from env; may be overridden by --worklog-dir argv in main().
WORKLOG_DIR = os.environ.get("WL_WORKLOG_DIR", None)  # type: str | None


# ── CLI helpers ────────────────────────────────────────────────────────

def _inject_worklog_dir(cmd):
    """Prepend --worklog-dir <WORKLOG_DIR> to a wl command if WORKLOG_DIR is set.

    Handles both string and list commands. Only wl commands are decorated;
    git/read/bare shell commands are returned unchanged.
    Returns (decorated_cmd, use_shell).
    """
    if not WORKLOG_DIR:
        return cmd, isinstance(cmd, str)
    # Normalize to list for injection
    if isinstance(cmd, str):
        s = cmd.strip()
        is_wl = s.startswith("wl ") or s == "wl"
        if not is_wl:
            return cmd, True
        # wl invocation: inject flag after "wl"
        parts = s.split()
        parts.insert(1, "--worklog-dir")
        parts.insert(2, WORKLOG_DIR)
        return parts, False
    else:
        parts = list(cmd)
        if not parts or parts[0] != "wl":
            return cmd, False
        parts.insert(1, "--worklog-dir")
        parts.insert(2, WORKLOG_DIR)
        return parts, False


def run_cmd(cmd):
    """Run a shell command and return (success, stdout, stderr)."""
    try:
        decorated, use_shell = _inject_worklog_dir(cmd)
        result = subprocess.run(
                decorated,
                shell=use_shell,
                capture_output=True, text=True, timeout=30,
                check=False,
            )
        return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "", "Command timed out"
    except Exception as e:  # noqa: BLE001
        return False, "", str(e)


def fetch_json(cmd):
    """Run a wl command and parse JSON output."""
    success, stdout, stderr = run_cmd(cmd)
    if not success:
        return None, stderr
    try:
        return json.loads(stdout), None
    except json.JSONDecodeError as e:
        return None, f"Failed to parse JSON: {e}"


# ── wl payload helpers ─────────────────────────────────────────────────

def normalize_item(raw):
    if not isinstance(raw, dict):
        return None
    iid = str(raw.get("id", ""))
    if not iid:
        return None
    return {
        "id": iid,
        "title": str(raw.get("title", "Untitled")),
        "status": str(raw.get("status", "unknown")),
        "priority": raw.get("priority"),
        "stage": raw.get("stage"),
        "parentId": raw.get("parentId"),
        "risk": raw.get("risk"),
        "effort": raw.get("effort"),
        "description": raw.get("description", ""),
        # Explicit ``## Impact`` sentence (epic SA-0MW6ER1NX0094QCG); "" when
        # absent or malformed so renderers can fall back to the user story.
        "impact": extract_impact(raw.get("description", "")),
        "group": raw.get("group"),
        "groupLabel": raw.get("groupLabel"),
        "needsProducerReview": raw.get("needsProducerReview"),
        "updatedAt": raw.get("updatedAt"),
    }


def extract_items(payload):
    """Mirror fetcher.ts extractItems for all known wl shapes."""
    if payload is None:
        return []
    if isinstance(payload, list):
        return [n for n in (normalize_item(x) for x in payload) if n]
    if isinstance(payload, dict):
        # results + workItem entries (wl next -n)
        if isinstance(payload.get("results"), list) and len(payload["results"]) > 0:
            out = []
            for entry in payload["results"]:
                if not isinstance(entry, dict):
                    continue
                wi = entry.get("workItem")
                if not wi:
                    continue
                if entry.get("group") is not None:
                    wi = dict(wi)
                    wi["group"] = entry["group"]
                if entry.get("groupLabel") is not None:
                    wi = dict(wi)
                    wi["groupLabel"] = entry["groupLabel"]
                n = normalize_item(wi)
                if n:
                    out.append(n)
            return out
        if isinstance(payload.get("workItems"), list) and len(payload["workItems"]) > 0:
            return [n for n in (normalize_item(x) for x in payload["workItems"]) if n]
        if isinstance(payload.get("workItem"), dict):
            n = normalize_item(payload["workItem"])
            return [n] if n else []
        if payload.get("id"):
            n = normalize_item(payload)
            return [n] if n else []
        if isinstance(payload.get("results"), list):
            return []
        if isinstance(payload.get("workItems"), list):
            return []
    return []


def get_browse_count(cli_count=None):
    if cli_count is not None:
        try:
            n = int(cli_count)
            return max(1, min(50, n))
        except Exception:  # noqa: BLE001,S110
            pass
    try:
        if HERDR_CONFIG_PATH.exists():
            data = json.loads(HERDR_CONFIG_PATH.read_text())
            n = int(data.get("browseItemCount", DEFAULT_BROWSE_COUNT))
            return max(1, min(50, n))
    except Exception:  # noqa: BLE001,S110
        pass
    return DEFAULT_BROWSE_COUNT


# ── Herdr pipeline (mirrors fetcher.ts + smart-selection + grouping) ───

def is_mandatory(item):
    return item.get("priority") == "critical" or (
        item.get("status") == "completed" and item.get("stage") == "in_review"
    )


def select_work_items(items, browse_count):
    """Mirror smart-selection.ts selectWorkItems."""
    root_only = [i for i in items if not i.get("parentId")]
    actionable = [i for i in root_only if i.get("stage") != "done"]
    criticals = [i for i in actionable if i.get("priority") == "critical"]
    reviews = [
        i for i in actionable
        if i.get("status") == "completed" and i.get("stage") == "in_review" and i.get("priority") != "critical"
    ]
    others = [i for i in actionable if not is_mandatory(i)]
    others_limit = max(0, browse_count - (len(criticals) + len(reviews)))
    return criticals + reviews + others[:others_limit]


def extract_file_paths(description: str):
    """Mirror grouping.ts extractFilePaths."""
    if not description or not description.strip():
        return []
    # Find "Key Files" header (case-insensitive, optional #/**, colon)
    m = re.search(r"^#{0,3}\s*\*{0,2}key files:?\*{0,2}\s*$", description, re.IGNORECASE | re.MULTILINE)
    if not m:
        return []
    after = description[m.end():]
    paths = []
    for line in after.split("\n"):
        trimmed = line.strip()
        if re.match(r"^#{1,3}\s", trimmed):
            break
        if re.match(r"^\*{1,2}\w.*:\*{0,2}\s*$", trimmed) and not re.match(r"^[-*]\s", trimmed):
            break
        if re.match(r"\*{0,2}key files:?\*{0,2}\s*$", trimmed, re.IGNORECASE) and not re.match(r"^[-*]\s", trimmed):
            break
        path_candidate = None
        bm = re.match(r"^[-*]\s+`([^`]+)`", trimmed)
        if bm:
            path_candidate = bm.group(1).strip()
        else:
            pm = re.match(r"^[-*]\s+([^\s]+)", trimmed)
            if pm:
                path_candidate = pm.group(1).strip()
        if not path_candidate:
            continue
        if re.match(r"^https?://", path_candidate, re.IGNORECASE):
            continue
        if "/" not in path_candidate:
            continue
        if not re.search(r"\.([a-zA-Z0-9]+)$", path_candidate):
            continue
        paths.append(path_candidate)
    return paths


def group_items_by_file_paths(items, max_groups=3):
    item_group = {}
    group_paths = {}
    restricted = set()
    next_group = 1
    for item in items:
        iid = item["id"]
        fps = item.get("filePaths", [])
        if not fps:
            item_group[iid] = next_group
            group_paths[next_group] = set()
            restricted.add(next_group)
            next_group += 1
            continue
        assigned = False
        groups_to_check = min(max_groups, next_group - 1)
        for g in range(1, groups_to_check + 1):
            if g not in group_paths:
                continue
            if g in restricted:
                continue
            if any(fp in group_paths[g] for fp in fps):
                continue
            # no conflict → assign
            for fp in fps:
                group_paths[g].add(fp)
            item_group[iid] = g
            assigned = True
            break
        if not assigned:
            ng = next_group
            group_paths[ng] = set(fps)
            item_group[iid] = ng
            next_group += 1
    return item_group


def assign_item_groups(items, max_groups=3):
    result = {}
    next_group = 1

    def remap(file_groups, start):
        uniq = sorted(set(file_groups.values()))
        m = {g: start + i for i, g in enumerate(uniq)}
        return m, len(uniq)

    def label_counter(file_groups):
        uniq = sorted(set(file_groups.values()))
        return {g: i + 1 for i, g in enumerate(uniq)}

    critical = [x for x in items if x.get("priority") == "critical"]
    if critical:
        fg = group_items_by_file_paths(critical, max_groups)
        mp, cnt = remap(fg, next_group)
        lc = label_counter(fg)
        for iid, g in fg.items():
            result[iid] = {"group": mp[g], "groupLabel": f"Critical Group {lc[g]}"}
        next_group += cnt

    group_n = [x for x in items if x.get("priority") != "critical" and x.get("stage") in ("in_progress", "plan_complete", "intake_complete")]
    if group_n:
        fg = group_items_by_file_paths(group_n, max_groups)
        mp, cnt = remap(fg, next_group)
        lc = label_counter(fg)
        for iid, g in fg.items():
            result[iid] = {"group": mp[g], "groupLabel": f"Group {lc[g]}"}
        next_group += cnt

    idea = [x for x in items if x.get("priority") != "critical" and x.get("stage") == "idea"]
    if idea:
        for it in idea:
            result[it["id"]] = {"group": next_group, "groupLabel": "Idea"}
        next_group += 1

    other = [x for x in items if x.get("priority") != "critical" and x.get("stage") not in ("in_review", "in_progress", "plan_complete", "intake_complete", "idea")]
    if other:
        for it in other:
            result[it["id"]] = {"group": next_group, "groupLabel": "Other"}
        next_group += 1

    in_review = [x for x in items if x.get("priority") != "critical" and x.get("stage") == "in_review"]
    if in_review:
        for it in in_review:
            result[it["id"]] = {"group": next_group, "groupLabel": "In Review"}
        next_group += 1

    return result


WITHIN_STAGE = {"in_progress": 0, "plan_complete": 1, "intake_complete": 2}
WITHIN_PRIO = {"high": 0, "medium": 1, "low": 2}
DEFAULT_PRIO = 1

def compare_items(a, b):
    sa = WITHIN_STAGE.get(a.get("stage") or "", 3)
    sb = WITHIN_STAGE.get(b.get("stage") or "", 3)
    if sa != sb:
        return sa - sb
    pa = WITHIN_PRIO.get((a.get("priority") or "").lower(), DEFAULT_PRIO)
    pb = WITHIN_PRIO.get((b.get("priority") or "").lower(), DEFAULT_PRIO)
    if pa != pb:
        return pa - pb
    return (a["id"] > b["id"]) - (a["id"] < b["id"])


def regroup_work_items(items, max_groups=3):
    groupable = [
        {"id": it["id"], "stage": it.get("stage"), "priority": it.get("priority"),
         "filePaths": extract_file_paths(it.get("description") or "")}
        for it in items
    ]
    gmap = assign_item_groups(groupable, max_groups)
    # sort by group then within-group order
    def sort_key(it):
        g = gmap.get(it["id"], {}).get("group", 9999)
        stage_ord = WITHIN_STAGE.get(it.get("stage") or "", 3)
        prio_ord = WITHIN_PRIO.get((it.get("priority") or "").lower(), DEFAULT_PRIO)
        return (g, stage_ord, prio_ord, it["id"])
    sorted_items = sorted(items, key=sort_key)
    for it in sorted_items:
        a = gmap.get(it["id"])
        if a:
            it["group"] = a["group"]
            it["groupLabel"] = a["groupLabel"]
    return sorted_items


def merge_unique_by_id(*arrays):
    seen = set()
    out = []
    for arr in arrays:
        for it in arr:
            if it["id"] not in seen:
                seen.add(it["id"])
                out.append(it)
    return out


def fetch_herdr_selection_list(browse_count=None):
    """Fetch the Herdr selection list (sole ranking path)."""
    count = get_browse_count(browse_count)
    # wl next -n N --include-in-progress
    nxt_data, nxt_err = fetch_json(f"wl next -n {count} --include-in-progress --json")
    wl_next_items = extract_items(nxt_data) if nxt_data else []

    # Mandatory subsets via wl list (fetchMandatorySubsets)
    crit_data, crit_err = fetch_json("wl list --priority critical --root-only --json")
    crit_items = extract_items(crit_data) if crit_data else []

    rev_data, rev_err = fetch_json("wl list --status completed --stage in_review --root-only --json")
    rev_items = extract_items(rev_data) if rev_data else []

    merged = merge_unique_by_id(wl_next_items, crit_items, rev_items)
    selected = select_work_items(merged, count)
    regrouped = regroup_work_items(selected)
    errors = {}
    if nxt_err:
        errors["wl_next"] = nxt_err
    if crit_err and not crit_data:
        errors["critical"] = crit_err
    if rev_err and not rev_data:
        errors["in_review"] = rev_err
    return regrouped, errors


def get_in_progress_items():
    """Fetch items currently in progress (for Yesterday calc fallback)."""
    data, err = fetch_json("wl in_progress --json")
    if data and data.get("success"):
        return [n for n in (normalize_item(x) for x in data.get("workItems", [])) if n], None
    # also try wl list --status in_progress
    if data is None:
        data2, err2 = fetch_json("wl list --status in_progress --json")
        if data2:
            return extract_items(data2), None
        return [], err or err2 or "No in_progress items"
    return [], err or "No in_progress items"


# ── TTS helpers ──────────────────────────────────────────────────────

def ordinal(n):
    """Return ordinal string: 1st, 2nd, 3rd, 4th, etc."""
    n = int(n)
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def format_date_tts(dt):
    """Format a datetime as TTS-friendly text: '5th September 2026'"""
    months = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December"
    ]
    return f"{ordinal(dt.day)} {months[dt.month - 1]} {dt.year}"


def format_time_tts(dt):
    """Format a time as TTS-friendly: '6:00 am' or '6:30 pm'"""
    hour = dt.hour
    minute = dt.minute
    period = "am" if hour < 12 else "pm"
    display_hour = hour % 12
    if display_hour == 0:
        display_hour = 12
    if minute == 0:
        return f"{display_hour}:00 {period}"
    return f"{display_hour}:{minute:02d} {period}"


def format_datetime_tts(dt):
    """Full TTS datetime: '5th September 2026 6:00 am'"""
    return f"{format_date_tts(dt)} {format_time_tts(dt)}"


# ── Time window ─────────────────────────────────────────────────────

def parse_start_time(s: str):
    """Parse --startTime into a naive local datetime. Supports ISO8601 and common variants."""
    s = s.strip()
    # allow 'Z' suffix
    s_norm = s.replace("Z", "")
    # try fromisoformat after normalizing space/T
    for fmt in (
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
        "%H:%M:%S",
        "%H:%M",
    ):
        try:
            dt = datetime.strptime(s_norm, fmt).replace(tzinfo=timezone.utc)
            # date-only → treat as midnight (caller decides hour)
            if fmt == "%Y-%m-%d" or fmt == "%Y/%m/%d":
                dt = dt.replace(hour=DEFAULT_WINDOW_START_HOUR)
            elif fmt in ("%H:%M", "%H:%M:%S"):
                today = datetime.now(tz=timezone.utc).astimezone().replace(tzinfo=None).replace(hour=dt.hour, minute=dt.minute, second=getattr(dt, 'second', 0), microsecond=0)
                # if time-only and today is in future, use yesterday
                if today > datetime.now(tz=timezone.utc).astimezone().replace(tzinfo=None):
                    today -= timedelta(days=1)
                return today
            return dt
        except ValueError:
            continue
    # fallback: fromisoformat
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:  # noqa: BLE001,S110
        pass
    raise ValueError(f"Cannot parse --startTime '{s}'. Use ISO8601 e.g. 2026-09-03T06:00:00")


def compute_window(start_time_str=None, duration_hours=None, now=None):
    """Return (window_start, window_end) as naive local datetimes."""
    if now is None:
        now = datetime.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
    if start_time_str is not None:
        ws = parse_start_time(start_time_str)
        hours = float(duration_hours) if duration_hours is not None else DEFAULT_WINDOW_HOURS
        we = ws + timedelta(hours=hours)
        return ws, we
    # default: calendar previous day 06:00 -> today 06:00
    today6 = now.replace(hour=DEFAULT_WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    window_start = today6 - timedelta(days=1)
    hours = float(duration_hours) if duration_hours is not None else DEFAULT_WINDOW_HOURS
    window_end = window_start + timedelta(hours=hours)
    return window_start, window_end


def parse_updated_at(s):
    if not s:
        return None
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:  # noqa: BLE001  
        return None


def in_window(item, window_start, window_end):
    ua = parse_updated_at(item.get("updatedAt") or item.get("createdAt") or "")
    if ua is None:
        return False
    return window_start <= ua < window_end


def priority_sort_key(item):
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    p = (item.get("priority") or "").lower()
    return order.get(p, 4)


def extract_user_story(description):
    if not description:
        return ""
    for line in description.split("\n"):
        s = line.strip()
        if s.startswith(("- As a", "**As a")):
            return s.lstrip("- ").lstrip("*").rstrip("*").strip()[:200]
        if s.startswith("As a"):
            return s[:200]
    return ""


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_PREFIX_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


def _strip_markdown_emphasis(text):
    """Remove markdown emphasis markers so the sentence is TTS-friendly.

    Strong emphasis (``**text**``/``__text__``) goes first, then single
    emphasis (``*text*``/``_text_``) — the latter restricted to marker pairs
    that do not sit inside a word, so a snake_case identifier such as
    ``deck_setup`` is never mangled into emphasis (SA-0MW6EUQ16003QBVL).
    """
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    s = re.sub(r"__(.+?)__", r"\1", s)
    s = re.sub(r"\*([^*]+)\*", r"\1", s)
    s = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", s)
    return s.strip().strip("*_").strip()


def extract_impact(description):
    """Read an item's ``## Impact`` sentence, trimmed of markdown emphasis.

    Work items may carry an explicit ``## Impact`` section whose first
    paragraph is one sentence describing the user-experience impact of the
    change. The section ends at the next heading of *any* level — so neither a
    later ``## Acceptance Criteria`` nor a deeper ``#### Notes`` sub-heading
    bleeds its markup into the spoken sentence. Returns ``""`` for a missing,
    empty or malformed section (and for a missing/non-string description)
    without raising, letting renderers fall back to the existing
    ``Title — user story`` phrasing.
    """
    if not isinstance(description, str) or not description.strip():
        return ""
    lines = description.split("\n")
    for index, line in enumerate(lines):
        heading = _HEADING_RE.match(line.strip())
        if not heading:
            continue
        label = heading.group(2).strip().rstrip(":").strip().lower()
        if not re.match(r"^impact\b", label):
            continue
        body = []
        for nxt in lines[index + 1:]:
            stripped = nxt.strip()
            if _HEADING_RE.match(stripped):
                break  # a heading at any level ends the section
            if not stripped:
                if body:  # first paragraph only — stop at the blank line
                    break
                continue
            body.append(stripped)
        if not body:
            return ""
        return _strip_markdown_emphasis(_BULLET_PREFIX_RE.sub("", " ".join(body)))
    return ""


#: Work item ids as they appear in rendered text (bare or in brackets).
_SPOKEN_ID_RE = re.compile(r"\b[A-Z]{2,}-\d[A-Z0-9]{6,}\b")
_SPOKEN_ID_BRACKET_RE = re.compile(r"\s*\((?=[A-Z]{2,}-\d)[A-Za-z0-9\-]+\)")
#: Sentence boundary used to keep one sentence per item in the read budget.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[\"'(]?[A-Z])")


def _sanitize_spoken_text(text):
    """Make *text* safe to read aloud.

    Removes markdown emphasis, backticks, work item ids (bare or bracketed)
    and underscores, because a TTS engine reads them as noise
    (SA-0MW6EUQVW008N4BA). Whitespace is collapsed so removals never leave
    double spaces behind.
    """
    if not text:
        return ""
    s = _strip_markdown_emphasis(str(text))
    s = s.replace("`", "")
    s = _SPOKEN_ID_BRACKET_RE.sub("", s)
    s = _SPOKEN_ID_RE.sub("", s)
    s = s.replace("_", " ")
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def _first_sentence(text):
    """Return *text* up to and including its first sentence-ending punctuation.

    The standup report budgets roughly one sentence per item, so a longer (or
    malformed) ``## Impact`` paragraph must not push the reading time past the
    ~2-minute target (SA-0MW6EUQVW008N4BA).
    """
    if not text:
        return ""
    return _SENTENCE_SPLIT_RE.split(text.strip(), maxsplit=1)[0].strip()


def _spoken_report_lines(lines):
    """Sanitise rendered item/blocker lines for TTS, keeping their indentation."""
    out = []
    for line in lines or []:
        stripped = line.lstrip()
        indent = line[: len(line) - len(stripped)]
        out.append(f"{indent}{_sanitize_spoken_text(stripped)}" if stripped else line)
    return out


def extract_problem(description):
    if not description:
        return ""
    lines = description.split("\n")
    for i, line in enumerate(lines):
        if "problem statement" in line.lower():
            for j in range(i + 1, min(i + 5, len(lines))):
                s = lines[j].strip()
                if s and not s.startswith("#") and not s.startswith("-"):
                    return s[:200]
    return ""


def format_item(item, verbose=False):
    title = item.get("title", "Untitled")
    item_id = item.get("id", "UNKNOWN")
    desc = item.get("description", "")
    status = item.get("status", "unknown")
    us = extract_user_story(desc)
    if us:
        summary = us
    else:
        prob = extract_problem(desc)
        if prob:
            summary = prob
        else:
            summary = ""
            for line in desc.split("\n"):
                s = line.strip()
                if s and not s.startswith("#") and len(s) > 20:
                    summary = s[:200]
                    break
    line = f"- **{title}** ({item_id})"
    if summary:
        line += f" — {summary}"
    if verbose:
        line += f" [{status}]"
    return line


def fetch_blockers(items):
    """Check wl dep list for each item; return blocker strings."""
    blockers = []
    for it in items:
        iid = it["id"]
        data, _err = fetch_json(f"wl dep list {iid} --json")
        if not data:
            continue
        deps = []
        if isinstance(data, dict):
            if isinstance(data.get("dependencies"), list):
                deps = data["dependencies"]
            elif isinstance(data.get("workItems"), list):
                deps = data["workItems"]
            elif isinstance(data.get("blockedBy"), list):
                deps = data["blockedBy"]
        # blocked status also counts
        if it.get("status") == "blocked" and not deps:
            blockers.append(f"- **{it.get('title')}** ({iid}): status is blocked")
            continue
        for d in deps:
            if isinstance(d, dict):
                did = d.get("id", "?")
                dtitle = d.get("title", did)
                dstatus = d.get("status", "")
                # consider open/in_progress blockers as real blockers
                if dstatus in ("open", "in_progress", "blocked"):
                    blockers.append(f"- **{it.get('title')}** ({iid}) blocked by **{dtitle}** ({did})")
                    break
    return blockers


def fetch_all_completions_in_window(window_start, window_end):
    """Fetch ALL completed/in_review items whose updatedAt falls within window (not limited to Herdr list)."""
    data, _err = fetch_json("wl list --status completed --stage in_review --json")
    if not data:
        return []
    items = extract_items(data)
    return [i for i in items if in_window(i, window_start, window_end)]


def _git_dir_flag():
    """Return git -C flag list for WORKLOG_DIR's project root, if set."""
    if WORKLOG_DIR:
        # WORKLOG_DIR is the .worklog dir; project root is its parent.
        root = str(Path(WORKLOG_DIR).resolve().parent)
        return ["-C", root]
    return []


def _run_git(args):
    """Run a git command (args without 'git') anchored to WORKLOG_DIR's root."""
    git_prefix = _git_dir_flag()
    cmd = ["git"] + git_prefix + args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "", "Command timed out"
    except Exception as e:  # noqa: BLE001
        return False, "", str(e)


def get_snapshot_before(window_start):
    """Find the latest full snapshot commit before window_start. Returns hash or None."""
    if window_start is None:
        return None
    try:
        date_str = window_start.strftime("%Y-%m-%dT%H:%M:%S")
        success, stdout, _stderr = _run_git(["log", "--all", f'--before={date_str}', "--format=%H", "-n", "20", "--", ".worklog/worklog-data.jsonl"])
        if not success or not stdout.strip():
            return None
        hashes = [h.strip() for h in stdout.strip().splitlines() if h.strip()]
        for h in hashes:
            s2, out2, _ = _run_git(["show", f"{h}:.worklog/worklog-data.jsonl"])
            head_line = out2.splitlines()[0] if out2 else ""
            if s2 and head_line:
                if '"kind":"full"' in head_line or '"kind": "full"' in head_line:
                    return h
                if "__worklog_sync__" not in head_line:
                    return h
        return None
    except Exception:  # noqa: BLE001  
        return None


def load_snapshot_map(snapshot_hash):
    """Load snapshot work items into id -> (status, stage) map."""
    success, stdout, _stderr = _run_git(["show", f"{snapshot_hash}:.worklog/worklog-data.jsonl"])
    if not success or not stdout:
        return {}
    before = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001,S112
            continue
        if rec.get("__worklog_sync__"):
            continue
        if rec.get("type") == "workitem" and rec.get("data"):
            d = rec["data"]
            iid = d.get("id")
            if iid:
                before[iid] = (d.get("status"), d.get("stage"))
        elif rec.get("id"):
            iid = rec.get("id")
            if iid:
                before[iid] = (rec.get("status"), rec.get("stage"))
    return before


def detect_regressions(window_start, window_end):
    """Items that were completed/in_review before window_start and have
    since slipped to a non-terminal state (status != completed, or stage
    not in in_review/done).

    The forward release transition completed/in_review → completed/done
    (``completed``/``done``) is NOT a regression.
    """
    if window_start is None or window_end is None:
        return []
    snapshot_hash = get_snapshot_before(window_start)
    if not snapshot_hash:
        return []
    before = load_snapshot_map(snapshot_hash)
    if not before:
        return []
    data, _err = fetch_json("wl list --json")
    if not data:
        return []
    current = extract_items(data)
    regs = []
    for item in current:
        iid = item["id"]
        prev = before.get(iid)
        if not prev:
            continue
        prev_status, prev_stage = prev
        if prev_status == "completed" and prev_stage == "in_review":
            cur_status = item.get("status")
            cur_stage = item.get("stage")
            # Terminal states for a completed item: awaiting-release (in_review)
            # or released (done).  Any transition away from these is a regression
            # (backward slip).  The forward release transition
            # completed/in_review → completed/done must NOT be flagged.
            is_regressed = (cur_status != "completed") or (cur_stage not in ("in_review", "done"))
            if is_regressed and in_window(item, window_start, window_end):
                    regs.append(item)
    seen = set()
    out = []
    for it in sorted(regs, key=lambda x: x["id"]):
        if it["id"] not in seen:
            seen.add(it["id"])
            out.append(it)
    return out


def _format_item_tts(item):
    """TTS-friendly single line: impact sentence first, else 'Title — user story'.

    Impact-first rendering (epic SA-0MW6ER1NX0094QCG): the explicit ``##
    Impact`` sentence says what the user gained, so it is preferred over the
    technical user story. An empty or missing impact falls back to the legacy
    ``Title — user story`` phrasing, and a multi-sentence impact is trimmed to
    its first sentence so the report stays inside the ~2-minute read budget.
    Spoken lines never carry ids, backticks or underscores.
    """
    title = _sanitize_spoken_text(item.get("title") or "Untitled") or "Untitled"
    desc = item.get("description", "") or ""
    # Prefer the structured field; read it from the description for raw items.
    impact = str(item.get("impact") or "").strip() or extract_impact(desc)
    summary = _first_sentence(_sanitize_spoken_text(impact)) if impact else ""
    if not summary:
        us = extract_user_story(desc)
        if us:
            summary = us
        else:
            prob = extract_problem(desc)
            if prob:
                summary = prob
            else:
                summary = ""
                for line in desc.split("\n"):
                    s = line.strip()
                    if s and not s.startswith("#") and len(s) > 20:
                        summary = s[:200]
                        break
    # Clean markdown emphasis / code punctuation for TTS
    summary = _sanitize_spoken_text(summary).lstrip("- *").strip()
    if summary:
        return f"  - {title} — {summary}"
    return f"  - {title}"


def _format_blocker_tts(blocker_raw):
    """Convert raw blocker string to TTS-friendly 'Blocked on X, because Y' if possible."""
    # blocker_raw already looks like '- **Title** (ID) blocked by **Other** (ID)' or '- **Title** (ID): status is blocked'
    # Produce a spoken form without IDs, backticks, underscores or markdown.
    s = _sanitize_spoken_text(blocker_raw).lstrip("- ").strip()
    if "blocked by" in s:
        parts = s.split("blocked by")
        return f"  - Blocked on {parts[0].strip()}, because blocked by {parts[1].strip()}"
    if "status is blocked" in s:
        title = s.replace("status is blocked", "").replace(":", "").strip()
        return f"  - Blocked on {title}, because its status is blocked"
    return f"  - {s}"


def _structured_item(item):
    """Minimal structured item data for agent-side, impact-first rendering.

    The script stays deterministic: it emits data, the invoking agent clusters
    and renders. ``impact`` is "" when the item has no ``## Impact`` section.
    """
    return {
        "id": item.get("id"),
        "title": item.get("title", "Untitled"),
        "status": item.get("status"),
        "priority": item.get("priority"),
        "impact": item.get("impact", ""),
    }


def _structured_items(items):
    return [_structured_item(it) for it in items]


def generate_report(verbose=False, browse_count=None, window_start=None, window_end=None):
    herdr_items, fetch_errors = fetch_herdr_selection_list(browse_count)
    herdr_items_sorted = sorted(herdr_items, key=lambda x: (x.get("group", 999), priority_sort_key(x)))

    # Yesterday: ALL completed/in_review items whose updatedAt falls within window (not limited to Herdr list).
    if window_start is not None and window_end is not None:
        try:
            fetched = fetch_all_completions_in_window(window_start, window_end)
            yesterday_items = sorted(fetched, key=lambda x: (x.get("updatedAt") or "", x["id"]))
        except Exception:  # noqa: BLE001  
            yesterday_all = [i for i in herdr_items_sorted if i.get("status") == "completed" and i.get("stage") == "in_review"]
            yesterday_items = [i for i in yesterday_all if in_window(i, window_start, window_end)]
    else:
        yesterday_items = [i for i in herdr_items_sorted if i.get("status") == "completed" and i.get("stage") == "in_review"]

    # Today: actionable open/in_progress/blocked items from Herdr list (the head)
    # status values use hyphen "in-progress" from wl (normalize preserves it)
    def _is_actionable(s):
        return s in ("open", "in_progress", "in-progress", "blocked")
    today_items = [i for i in herdr_items_sorted if _is_actionable(i.get("status")) and i.get("stage") != "done"]
    # If Herdr list is empty, today is empty (no fallback ranking per AC2)

    # Split today into critical (always included) and additional focus (fill to 5)
    today_critical_items = [i for i in today_items if (i.get("priority") or "").lower() == "critical"]
    today_non_critical = [i for i in today_items if (i.get("priority") or "").lower() != "critical"]
    if len(today_critical_items) >= 5:
        today_additional_items = []
    else:
        needed = 5 - len(today_critical_items)
        today_additional_items = today_non_critical[:needed]

    # Blockers: among today items, check deps (cap to avoid many wl calls)
    blocker_lines = fetch_blockers(today_items[:10])
    for it in today_items:
        if it.get("status") == "blocked" and not any(it["id"] in b for b in blocker_lines):
            blocker_lines.append(f"- **{it.get('title')}** ({it['id']}): status is blocked")

    # Regressions: items that were completed/in_review before window but moved back during window
    try:
        regressions = detect_regressions(window_start, window_end)
    except Exception:  # noqa: BLE001  
        regressions = []

    # TTS-friendly formatted variants
    yesterday_tts = [_format_item_tts(i) for i in yesterday_items]
    critical_tts = [_format_item_tts(i) for i in today_critical_items]
    additional_tts = [_format_item_tts(i) for i in today_additional_items]
    blockers_tts = [_format_blocker_tts(b) for b in blocker_lines]
    regressions_tts = [_format_item_tts(i) for i in regressions]

    return {
        "herdr_count": len(herdr_items_sorted),
        "herdr": [format_item(i, verbose) for i in herdr_items_sorted],
        "yesterday": [format_item(i, verbose) for i in yesterday_items],
        "yesterday_count": len(yesterday_items),
        "yesterday_tts": yesterday_tts,
        "yesterday_items": _structured_items(yesterday_items),
        "today": [format_item(i, verbose) for i in today_items],
        "today_count": len(today_items),
        "today_critical": [format_item(i, verbose) for i in today_critical_items],
        "today_critical_count": len(today_critical_items),
        "today_critical_tts": critical_tts,
        "today_critical_items": _structured_items(today_critical_items),
        "today_additional": [format_item(i, verbose) for i in today_additional_items],
        "today_additional_count": len(today_additional_items),
        "today_additional_tts": additional_tts,
        "today_additional_items": _structured_items(today_additional_items),
        "regressions": [format_item(i, verbose) for i in regressions],
        "regressions_count": len(regressions),
        "regressions_tts": regressions_tts,
        "regressions_items": _structured_items(regressions),
        "blockers": blocker_lines,
        "blockers_tts": blockers_tts,
        "window": {
            "start": window_start.isoformat() if window_start else None,
            "end": window_end.isoformat() if window_end else None,
        },
        # Project name (resolved from config.yaml projectName, then worklog parent dir, then cwd)
        "project_name": resolve_project_name(worklog_dir=WORKLOG_DIR),
        # compat keys for older callers/tests
        "queue": [format_item(i, verbose) for i in herdr_items_sorted],
        "queue_count": len(herdr_items_sorted),
        "in_progress": [],
        "in_progress_count": 0,
        "errors": fetch_errors,
    }


def format_report(data, browse_count=None, project_name: str | None = None):
    """Render the deterministic FALLBACK markdown report (one line per item).

    This is not the clustered narrative: the invoking agent renders that from
    ``--json`` data per ``SKILL.md``. ``format_report`` stays the fallback for
    scheduled, non-agent runs — same five fixed sections, one impact-first
    line per item, no work item ids in the spoken output.

    Per-item lines come from the pre-formatted ``*_tts`` arrays when present
    and fall back to the legacy fields for back-compat consumers. Each
    ``*_tts`` line prefers the item's ``## Impact`` sentence and falls back to
    the ``Title — user story`` phrasing when ``impact`` is empty; a
    multi-sentence Impact is trimmed to its first sentence to keep the
    ~2-minute read budget. Lines are sanitised so an id, backtick or
    underscore never reaches a TTS engine.
    """
    now = datetime.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
    # Resolve project name: explicit arg > data dict > shared resolver with WORKLOG_DIR
    name = project_name or data.get("project_name") or resolve_project_name(worklog_dir=WORKLOG_DIR)
    lines = [f"## {name} Standup Report ({format_date_tts(now)})", ""]

    # Prefer TTS-friendly fields if present; fall back to legacy fields for back-compat
    yesterday_lines = data.get("yesterday_tts") if data.get("yesterday_tts") is not None else data.get("yesterday", [])
    critical_lines = data.get("today_critical_tts") if data.get("today_critical_tts") is not None else data.get("today_critical", [])
    additional_lines = data.get("today_additional_tts") if data.get("today_additional_tts") is not None else data.get("today_additional", [])
    blocker_tts_lines = data.get("blockers_tts") if data.get("blockers_tts") is not None else data.get("blockers", [])

    lines.append("### Since the last report, I completed...")
    lines.append("")
    if yesterday_lines:
        lines.extend(_spoken_report_lines(yesterday_lines))
    else:
        lines.append("  - Nothing completed in this window.")
    lines.append("")

    lines.append("### Open critical items")
    lines.append("")
    if critical_lines:
        lines.extend(_spoken_report_lines(critical_lines))
    else:
        lines.append("  - No open critical items.")
    lines.append("")

    lines.append("### Key upcoming work includes...")
    lines.append("")
    if additional_lines:
        lines.extend(_spoken_report_lines(additional_lines))
    else:
        # If critical already consumed 5+, note that explicitly; otherwise no additional
        crit_count = data.get("today_critical_count", len(critical_lines))
        if crit_count >= 5:
            lines.append("  - No additional items — my upcoming focus is entirely on critical work.")
        else:
            lines.append("  - No additional focus items scheduled.")
    lines.append("")

    # Regressions section (before Blockers)
    regressions_lines = data.get("regressions_tts") if data.get("regressions_tts") is not None else data.get("regressions", [])
    lines.append("### Regressions")
    lines.append("")
    if regressions_lines:
        lines.extend(_spoken_report_lines(regressions_lines))
    else:
        lines.append("  - No regressions — no items slipped back from completed.")
    lines.append("")

    lines.append("### Blockers")
    lines.append("")
    if blocker_tts_lines:
        lines.extend(_spoken_report_lines(blocker_tts_lines))
    else:
        lines.append("  - No immediate blockers.")
    # surface fetch errors quietly if any
    if data.get("errors"):
        for k, v in data["errors"].items():
            if v:
                lines.append("")
                lines.append(f"_Note: {k} fetch warning: {v}_")
                break
    return "\n".join(lines)


def _run_with_sync(report_fn, worklog_dir=None, no_sync=False, sync_fn=None):
    """Run ``wl sync`` before *report_fn* (non-fatal).

    The sync is the first worklog operation so the report's `wl next` / `wl
    list` fetches see the shared remote state (WL-0MUAD8U24001ZK5K AC2). It is
    non-fatal: a failed or skipped sync never prevents the report from being
    generated (AC4).

    Args:
        report_fn: Callable that builds the report data (the first fetch).
        worklog_dir: Optional explicit ``.worklog`` directory to sync.
        no_sync: Forwarded to the sync helper (``--no-sync`` escape hatch).
        sync_fn: Optional sync callable for tests; defaults to
            :func:`shared.worklog_sync.sync_worklog`.

    Returns:
        The value returned by *report_fn*.
    """
    sync = sync_fn or sync_worklog
    sync(worklog_dir=worklog_dir, no_sync=no_sync)
    return report_fn()


# ── Commit helpers ──────────────────────────────────────────────────
#
# The standup report is persisted to git so standup history is versioned
# automatically (SA-0MUDYRHVZ005PQP4). The commit/push is deliberately
# surgical (exactly the report file written by this run), non-fatal and
# lock-free, mirroring the sync-first pattern: any failure is a warning to
# stderr and the exit code is unchanged. ``--no-commit`` disables it entirely.

#: Branches the script refuses to auto-push to (repo policy: never push main).
PROTECTED_PUSH_BRANCHES = frozenset({"main", "master"})

#: Signature of the ``.githooks/pre-commit`` refusal on ``dev`` in the main
#: checkout: when a commit fails carrying this text, the guard refused it and
#: the helper retries through a temporary linked worktree instead.
_GUARD_REFUSAL_SIGNATURE = "Refusing to commit on 'dev' in the main checkout"

#: Upper bound (seconds) on a single git invocation so a hung git cannot hang
#: an agent session.
COMMIT_TIMEOUT = 60


def _warn(message):
    """Emit a non-fatal warning to stderr."""
    print(f"Warning: {message}", file=sys.stderr)


def _default_git_runner(project_root):
    """Return a runner that executes ``git`` with ``cwd=project_root``.

    Repository-override environment variables (``GIT_DIR`` &c.) are stripped so
    a leaked value cannot redirect the commit to another checkout (see
    ``docs/dev/test-isolation.md``). An inherited ``GIT_INDEX_FILE`` is kept
    **only when it belongs to *project_root*** (``git_env_for_repo``): the
    finish gate exports a temporary would-be-commit index for the suite it
    runs, and this runner must honour it for the repository under test while
    never staging a *fixture* repository's files into the gate's index
    (SA-0MVWQ4FZ4003S0GE). The runner mirrors :func:`_run_git` and never
    raises: any error is returned as ``(False, "", message)``.
    """
    def _run(args):
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=str(project_root),
                env=git_env_for_repo(project_root),
                capture_output=True,
                text=True,
                timeout=COMMIT_TIMEOUT,
                check=False,
            )
            return (
                result.returncode == 0,
                result.stdout.strip(),
                result.stderr.strip(),
            )
        except subprocess.TimeoutExpired:
            return False, "", "Command timed out"
        except Exception as e:  # noqa: BLE001
            return False, "", str(e)

    return _run


def _recovery_command(path_arg):
    """The operator recovery command named in rollback warnings."""
    return f"git reset -q -- '{path_arg}' && rm -f -- '{path_arg}'"


def _path_staged(run_git, path_arg):
    """True when *path_arg* already has a staged entry in the index."""
    ok, out, _err = run_git(["diff", "--cached", "--name-only", "--", path_arg])
    return bool(ok and out.strip())


def _path_tracked_in_head(run_git, path_arg, project_root):
    """True when *path_arg* is tracked by the current ``HEAD`` commit."""
    try:
        rel = os.path.relpath(path_arg, str(project_root))
    except ValueError:
        rel = path_arg
    ok, out, _err = run_git(["ls-tree", "--name-only", "HEAD", "--", rel])
    return bool(ok and out.strip())


def _rollback_report(run_git, path_arg, report_path, project_root, *,
                     remove_file, restore_tracked=False):
    """Undo this helper's staging (and file creation) in the main checkout.

    Unstages only *path_arg* — never an unqualified ``git reset``, which would
    drop unrelated staged work. An untracked report is deleted when
    *remove_file* is true; a report already tracked in ``HEAD`` is restored to
    its committed content when *restore_tracked* is true. Every step is
    best-effort and never raises (the helper's non-fatal contract).
    """
    run_git(["reset", "-q", "--", path_arg])
    tracked = _path_tracked_in_head(run_git, path_arg, project_root)
    if tracked and restore_tracked:
        run_git(["checkout", "--", path_arg])
        return
    if not tracked and remove_file:
        try:
            report_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            _warn(f"could not remove standup report {report_path}: {exc}")


def _cleanup_temp_worktree(run_git, wt, temp_parent):
    """Remove the temporary linked worktree and its parent directory."""
    ok, _out, err = run_git(["worktree", "remove", "--force", str(wt)])
    run_git(["worktree", "prune"])
    shutil.rmtree(temp_parent, ignore_errors=True)
    return ok, err


def _commit_via_temp_worktree(report_path, project_root, message, run_git,
                              *, path_arg):
    """Persist *report_path* through a temporary linked worktree, then push.

    Used when the main-checkout guard refused an in-place commit on ``dev``
    (SA-0MXNY876T002HFKY). The report is copied into a temporary worktree
    detached at the current ``dev`` tip, committed there (linked worktrees are
    always allowed by the hook), pushed as ``HEAD:dev``, and the worktree is
    removed. The main checkout never keeps a staged or untracked report: on
    success its local copy is restored/removed, and on any failure the
    staging is rolled back, the file removed/restored and a warning naming the
    recovery command emitted. Non-fatal and bounded like the in-place path.
    """
    root = Path(project_root).resolve()
    try:
        rel = report_path.resolve().relative_to(root)
    except ValueError:
        _rollback_report(run_git, path_arg, report_path, project_root,
                         remove_file=True, restore_tracked=True)
        _warn(
            "could not commit standup report through a temporary worktree: "
            f"{report_path} is outside the repository {root}; recovery: "
            f"{_recovery_command(path_arg)}"
        )
        return {
            "status": "failed",
            "step": "worktree",
            "error": "report outside repository",
        }

    temp_parent = Path(tempfile.mkdtemp(prefix="standup-commit-"))
    wt = temp_parent / "wt"
    wt_str = str(wt)

    def _fail(step, error):
        _cleanup_temp_worktree(run_git, wt, temp_parent)
        _rollback_report(run_git, path_arg, report_path, project_root,
                         remove_file=True, restore_tracked=True)
        _warn(
            f"could not commit standup report via temporary worktree "
            f"({step}): {error or 'unknown git error'}; recovery: "
            f"{_recovery_command(path_arg)}"
        )
        return {"status": "failed", "step": step, "error": error}

    ok, _out, err = run_git(["worktree", "add", "--detach", wt_str, "HEAD"])
    if not ok:
        return _fail("worktree_add", err)

    try:
        dest = wt / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(report_path, dest)
    except OSError as exc:
        return _fail("copy", str(exc))

    ok, _out, err = run_git(["-C", wt_str, "add", "--", str(rel)])
    if not ok:
        return _fail("add", err)

    ok, _out, _err = run_git(
        ["-C", wt_str, "diff", "--cached", "--quiet", "--", str(rel)]
    )
    if ok:
        _cleanup_temp_worktree(run_git, wt, temp_parent)
        return {"status": "no_changes"}

    ok, _out, err = run_git(
        ["-C", wt_str, "commit", "-m", message, "--", str(rel)]
    )
    if not ok:
        return _fail("commit", err)

    ok, _out, err = run_git(
        ["-C", wt_str, "push", "origin", f"HEAD:{PROTECTED_BRANCH}"]
    )
    if not ok:
        return _fail("push", err)

    cleaned, cleanup_err = _cleanup_temp_worktree(run_git, wt, temp_parent)
    _rollback_report(run_git, path_arg, report_path, project_root,
                     remove_file=True, restore_tracked=True)
    if not cleaned:
        _warn(
            "committed standup report via temporary worktree but could not "
            f"remove it cleanly: {cleanup_err or 'unknown git error'}; "
            f"recovery: git worktree remove --force '{wt}' && git worktree prune"
        )
    return {
        "status": "committed",
        "pushed": True,
        "branch": PROTECTED_BRANCH,
        "via": "temp_worktree",
    }


def commit_report_file(path, project_root, message=None, runner=None, *,
                       created_by_run=False):
    """Commit (and push) the standup report file just written.

    Only *path* is staged — never ``git add -A``/``.`` — so unrelated
    work-in-progress is never swept into the commit. The current branch is
    pushed unless it is protected (``main``/``master``), honouring the repo's
    "push only to dev" policy.

    Atomic and guard-safe (SA-0MXNY876T002HFKY): when the main-checkout guard
    refuses a commit on ``dev`` in the main checkout (the ``.githooks/pre-commit``
    refusal, override unset), the report is committed through a temporary
    linked worktree detached at the current ``dev`` tip and pushed as
    ``HEAD:dev``, then the worktree is removed — the main checkout never holds
    a staged or untracked report. Every failure path rolls the staging back,
    removes a report this run created (or a pre-staged orphan), and emits a
    warning naming the recovery command.

    The operation is **non-fatal**: every failure (non-git directory, unborn
    repo, unset author identity, missing upstream, offline push, push race) is
    logged as a warning to stderr and returned in the status dict. It never
    raises and never changes the caller's exit code. A file with no changes is
    an idempotent no-op.

    Args:
        path: The report file to commit (absolute, or relative to
            *project_root*).
        project_root: Project root the commit runs in (the git working tree).
        message: Commit message; a clear default is derived from *path*.
        runner: Optional injectable ``git`` runner for tests. It receives the
            argument list (without ``git``) and returns
            ``(success, stdout, stderr)``. Defaults to a subprocess runner
            anchored at *project_root*.
        created_by_run: True when the caller wrote the report file in this run,
            so a failure rolls back by deleting it.

    Returns:
        A status dict: ``{"status": "committed", "pushed": bool, ...}``,
        ``{"status": "no_changes"}``, or
        ``{"status": "failed", "step": ..., "error": ...}``.
    """
    report_path = Path(path)
    if not report_path.is_absolute():
        report_path = Path(project_root) / report_path
    path_arg = str(report_path)

    if message is None:
        message = f"chore(standup): add standup report {report_path.name}"

    run_git = runner or _default_git_runner(project_root)

    # A staged entry that predates this call is residue from an aborted prior
    # run: rollback must clear and delete it, not leave the main checkout dirty.
    was_staged = _path_staged(run_git, path_arg)
    remove_on_failure = was_staged or created_by_run

    # 1. Stage exactly this file (surgical; never add -A / .).
    ok, _stdout, err = run_git(["add", "--", path_arg])
    if not ok:
        # The add failed before touching the file (e.g. not a git repository):
        # only a pre-existing staged orphan is cleared, the written report is
        # left on disk (the long-standing non-fatal contract).
        _rollback_report(run_git, path_arg, report_path, project_root,
                         remove_file=was_staged)
        _warn(
            f"could not stage standup report for commit: {err or 'unknown git error'}; "
            f"recovery: {_recovery_command(path_arg)}"
        )
        return {"status": "failed", "step": "add", "error": err}

    # 2. Nothing staged for this path → idempotent no-op (also covers an
    #    ignored path, which is why the local exclusion must be removed).
    ok, _stdout, _err = run_git(["diff", "--cached", "--quiet", "--", path_arg])
    if ok:
        return {"status": "no_changes"}

    # 3. Commit exactly this path (ignores any unrelated staged changes).
    ok, _stdout, err = run_git(["commit", "-m", message, "--", path_arg])
    if not ok:
        refusal = main_checkout_dev_commit_refusal(project_root)
        if refusal and _GUARD_REFUSAL_SIGNATURE in (err or ""):
            # The guard refused the in-place commit on dev: roll back the
            # staging and persist through a temporary linked worktree instead.
            _rollback_report(run_git, path_arg, report_path, project_root,
                             remove_file=False)
            return _commit_via_temp_worktree(
                report_path, project_root, message, run_git, path_arg=path_arg
            )
        _rollback_report(run_git, path_arg, report_path, project_root,
                         remove_file=remove_on_failure)
        _warn(
            f"could not commit standup report: {err or 'unknown git error'}; "
            f"recovery: {_recovery_command(path_arg)}"
        )
        return {"status": "failed", "step": "commit", "error": err}

    # 4. Push the current branch, unless protected.
    ok, branch, _err = run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    if not ok or not branch:
        _warn("committed standup report but could not determine the current branch to push")
        return {"status": "committed", "pushed": False, "reason": "branch_unknown"}
    if branch in PROTECTED_PUSH_BRANCHES:
        _warn(
            f"committed standup report to local branch '{branch}' but did not "
            "push: refusing to push a protected branch"
        )
        return {
            "status": "committed",
            "pushed": False,
            "reason": "protected_branch",
            "branch": branch,
        }

    ok, _stdout, err = run_git(["push"])
    if not ok:
        _warn(
            f"committed standup report but could not push branch '{branch}': "
            f"{err or 'unknown git error'}"
        )
        return {
            "status": "committed",
            "pushed": False,
            "reason": "push_failed",
            "branch": branch,
            "error": err,
        }
    return {"status": "committed", "pushed": True, "branch": branch}


def _resolve_project_root():
    """Project root used for the default output path and the commit.

    The worklog parent when ``--worklog-dir`` / ``WL_WORKLOG_DIR`` is set
    (SA-0MTOMCML900254CI), otherwise cwd.
    """
    if WORKLOG_DIR:
        return str(Path(WORKLOG_DIR).resolve().parent)
    return str(Path.cwd().resolve())


# ── Podcast post-step ────────────────────────────────────────────────
#
# Right after the dated report is written and committed, an OPT-IN post-step
# publishes the day's episode by invoking ContentCreator's per-project
# standup→podcast entry point (SA-0MWHZ7MD6007R07Z). It mirrors the commit
# helper's contract: opt-in, non-fatal (every failure is a warning and never
# changes the exit code) and idempotent (ContentCreator reports
# ``up-to-date`` for an already-produced date).

#: Opt-in env flag. Default off: only the exact value ``"1"`` enables it.
PODCAST_OPT_IN_ENV = "STANDUP_PODCAST"

#: Env override for ContentCreator's entry point path.
PODCAST_SCRIPT_ENV = "STANDUP_PODCAST_SCRIPT"

#: Entry point location, relative to the project root (a sibling checkout).
PODCAST_SCRIPT_RELATIVE = Path("..") / "ContentCreator" / "scripts" / "standup-podcast.sh"

#: Upper bound (seconds) on the whole podcast invocation.
PODCAST_TIMEOUT = 1800


def podcast_hook_enabled(env=None):
    """Return True when the podcast post-step is opted in.

    Args:
        env: Environment mapping (defaults to ``os.environ``). Read at call
            time so tests and callers can override it.

    Returns:
        True only when the opt-in flag is exactly ``"1"``.
    """
    source = os.environ if env is None else env
    return str(source.get(PODCAST_OPT_IN_ENV, "")).strip() == "1"


def _podcast_slug(name):
    """Slugify a project name the way ContentCreator does."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _default_podcast_runner(project_root):
    """Return a runner that shells out to ``bash`` from *project_root*.

    Mirrors :func:`_default_git_runner`: it never raises, returning
    ``(returncode, stdout, stderr)`` for every outcome.
    """
    def _run(cmd):
        try:
            result = subprocess.run(
                cmd,
                cwd=str(project_root),
                capture_output=True,
                text=True,
                timeout=PODCAST_TIMEOUT,
                check=False,
            )
            return (result.returncode, result.stdout or "", result.stderr or "")
        except subprocess.TimeoutExpired:
            return (1, "", "Command timed out")
        except Exception as e:  # noqa: BLE001
            return (1, "", str(e))

    return _run


def publish_podcast_episode(report_path, project_root=None, env=None, runner=None):
    """Publish a standup report as a podcast episode (non-fatal).

    This is the post-step the implementation plan names
    ``_invoke_podcast_pipeline``: it invokes ContentCreator's entry point with
    the CLI-flags contract ``--project <slug> --report <path>``. It never
    raises and never changes the caller's exit code.

    Args:
        report_path: The standup report just written.
        project_root: Project root the report belongs to; defaults to
            :func:`_resolve_project_root`.
        env: Environment mapping (defaults to ``os.environ``).
        runner: Optional injectable runner for tests. It receives the argument
            list and returns ``(returncode, stdout, stderr)``. The default
            runs ``bash`` from *project_root*.

    Returns:
        A status dict: ``{"status": "published" | "up-to-date" | "skipped" |
        "failed", ...}``.
    """
    source = os.environ if env is None else env
    root = Path(project_root or _resolve_project_root())

    override = str(source.get(PODCAST_SCRIPT_ENV) or "").strip()
    script = Path(override) if override else root / PODCAST_SCRIPT_RELATIVE
    if not script.is_file():
        _warn(
            "standup podcast post-step skipped: ContentCreator entry point not "
            f"found at {script} (set {PODCAST_SCRIPT_ENV} to override)"
        )
        return {"status": "skipped", "reason": "script_missing", "script": str(script)}

    project_name = resolve_project_name(worklog_dir=str(root / ".worklog"))
    slug = _podcast_slug(project_name) or _podcast_slug(root.name)
    cmd = [
        "bash",
        str(script),
        "--project",
        slug,
        "--project-name",
        project_name,
        "--report",
        str(Path(report_path).resolve()),
    ]

    run = runner or _default_podcast_runner(root)
    try:
        returncode, stdout, stderr = run(cmd)
    except Exception as e:  # noqa: BLE001
        _warn(f"standup podcast post-step failed to run: {e}")
        return {"status": "failed", "reason": "runner_error", "error": str(e)}

    detail = ""
    for line in (stdout or "").splitlines():
        if line.startswith("standup-podcast-result:"):
            detail = line.split(":", 1)[1].strip()

    if returncode != 0:
        message = (stderr or stdout or "").strip().splitlines()
        tail = message[-1] if message else "no output"
        _warn(f"standup podcast post-step failed (exit {returncode}): {tail}")
        return {"status": "failed", "returncode": returncode, "detail": detail}

    if detail == "up-to-date":
        return {"status": "up-to-date", "returncode": 0, "detail": detail}
    return {"status": "published", "returncode": 0, "detail": detail}


def _maybe_publish_podcast(
    report_path, project_root, *, json_output, no_sync, no_commit, env=None, runner=None
):
    """Run the podcast post-step only in the triggering modes.

    ``--json``-to-stdout, ``--no-sync`` and ``--no-commit`` runs never trigger
    publication (they are the offline/deterministic and fetch-data paths), and
    the hook stays dormant unless :func:`podcast_hook_enabled` says otherwise.

    Returns:
        The :func:`publish_podcast_episode` status dict, or
        ``{"status": "disabled"}`` when gating excludes the run.
    """
    if json_output or no_sync or no_commit:
        return {"status": "disabled"}
    if not podcast_hook_enabled(env):
        return {"status": "disabled"}
    return publish_podcast_episode(
        report_path, project_root=project_root, env=env, runner=runner
    )


def main():
    global WORKLOG_DIR
    args = sys.argv[1:]

    # --worklog-dir: explicit project worklog (or WL_WORKLOG_DIR env). Apply
    # immediately so every subsequent wl call (including the first wl next)
    # targets the right database regardless of cwd.
    if "--worklog-dir" in args:
        _i = args.index("--worklog-dir")
        if _i + 1 < len(args) and not args[_i + 1].startswith("--"):
            WORKLOG_DIR = args[_i + 1]
            # normalize bare project-root path to <root>/.worklog
            try:
                _p = Path(WORKLOG_DIR)
                if _p.exists() and _p.name != ".worklog":
                    _cand = _p / ".worklog"
                    if _cand.exists() and _cand.is_dir():
                        WORKLOG_DIR = str(_cand.resolve())
                else:
                    WORKLOG_DIR = str(_p.resolve()) if _p.exists() else WORKLOG_DIR
            except Exception as _e:  # noqa: BLE001,S110
                pass

    # Agent-clustered persistence helper (SA-0MXNY876T002HFKY): persist an
    # already-written report file through the shared commit helper and exit.
    # Non-fatal: the status warnings go to stderr and the exit code stays 0.
    commit_report_arg = None
    for _i, _arg in enumerate(args):
        if _arg == "--commit-report" and _i + 1 < len(args):
            commit_report_arg = args[_i + 1]
            break
        if _arg.startswith("--commit-report="):
            commit_report_arg = _arg.split("=", 1)[1]
            break
    if commit_report_arg is not None:
        _project_root = _resolve_project_root()
        _target = Path(commit_report_arg)
        if not _target.is_absolute() and not _target.exists():
            _target = Path(_project_root) / _target
        commit_report_file(
            str(_target), _project_root, created_by_run=True
        )
        return 0

    json_output = "--json" in args
    verbose = "--verbose" in args
    no_sync = "--no-sync" in args
    no_commit = "--no-commit" in args
    output_path = None
    browse_count = None
    start_time_str = None
    duration_hours = None

    if "--output-path" in args:
        idx = args.index("--output-path")
        if idx + 1 < len(args):
            output_path = args[idx + 1]
    if "--count" in args:
        idx = args.index("--count")
        if idx + 1 < len(args):
            try:
                browse_count = int(args[idx + 1])
            except Exception as _e:  # noqa: BLE001,S110
                pass
    # also support -n
    if "-n" in args and browse_count is None:
        idx = args.index("-n")
        if idx + 1 < len(args):
            try:
                browse_count = int(args[idx + 1])
            except Exception as _e:  # noqa: BLE001,S110
                pass
    if "--startTime" in args:
        idx = args.index("--startTime")
        if idx + 1 < len(args):
            start_time_str = args[idx + 1]
    if "--duration" in args:
        idx = args.index("--duration")
        if idx + 1 < len(args):
            duration_hours = args[idx + 1]

    # --help
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0

    try:
        window_start, window_end = compute_window(start_time_str, duration_hours)
    except Exception as e:  # noqa: BLE001
        print(f"Error: {e}", file=sys.stderr)
        return 1

    data = _run_with_sync(
        lambda: generate_report(
            verbose=verbose,
            browse_count=browse_count,
            window_start=window_start,
            window_end=window_end,
        ),
        worklog_dir=WORKLOG_DIR,
        no_sync=no_sync,
    )

    if json_output:
        output = json.dumps(data, indent=2)
    else:
        output = format_report(data, browse_count)

    if output_path:
        # Explicit --output-path: write here (either format), no default dated file.
        with open(output_path, "w") as f:
            f.write(output)
        print(f"Report written to {output_path}", file=sys.stderr)
        if not no_commit:
            # The file is written cwd-relative; commit the actual written path.
            commit_report_file(
                os.path.abspath(output_path),
                _resolve_project_root(),
                created_by_run=True,
            )
        try:
            _maybe_publish_podcast(
                os.path.abspath(output_path),
                _resolve_project_root(),
                json_output=json_output,
                no_sync=no_sync,
                no_commit=no_commit,
            )
        except Exception as e:  # noqa: BLE001
            _warn(f"standup podcast post-step skipped: {e}")
    elif json_output:
        # --json without --output-path: stream raw JSON to stdout (documented
        # fetch-data contract). The default dated file applies to the rendered
        # markdown report only, so a JSON artifact is never written to a .md file.
        print(output)
    else:
        # Default output path: ./standups/YYYY_MM_DD.md relative to project root
        project_root = _resolve_project_root()
        today = datetime.now(tz=timezone.utc).astimezone().replace(tzinfo=None).strftime("%Y_%m_%d")
        standups_dir = Path(project_root) / "standups"
        standups_dir.mkdir(parents=True, exist_ok=True)
        output_path = str(standups_dir / f"{today}.md")
        with open(output_path, "w") as f:
            f.write(output)
        print(f"Report written to {output_path}", file=sys.stderr)
        if not no_commit:
            commit_report_file(output_path, project_root, created_by_run=True)
        try:
            _maybe_publish_podcast(
                output_path,
                project_root,
                json_output=json_output,
                no_sync=no_sync,
                no_commit=no_commit,
            )
        except Exception as e:  # noqa: BLE001
            _warn(f"standup podcast post-step skipped: {e}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
