#!/usr/bin/env bash
# hygiene_check.sh — Periodic stash and worktree hygiene check.
#
# Reports orphaned stashes (no matching open work item), dirty main
# checkouts, stale (debris) worktrees — trees outside the repository's
# worktree root or belonging to a terminal work item — with the prune remedy,
# and stale `.git/objects/pack` garbage / `fetch-pack` keep files.
# It also reports the count and size of any `audit-exec-*` audit execution
# worktrees (SA-0MXL2DU2X0076MVO): a killed or timed-out audit leaves its
# throwaway checkout behind, and the audit runner reaps those at audit start.
# It reports claim drift (SA-0MXQ494MI000JBS8): stale in-progress
# dispatcher-family claims with no live pane or claim lock, and assignees with
# no dispatch/start comment trace (`scripts/check_claim_drift.py`).
# Designed to run periodically (cron, CI, or manually).
#
# Usage:
#   scripts/hygiene_check.sh [--json] [--repo-root PATH]
#
# Exit codes:
#   0  — OK (no issues or only matched stashes)
#   1  — Warnings (orphaned stashes or dirty checkouts found)
#   2  — Error (script failure)
#
# Related work item: SA-0MT4DFE8Y004J8SP

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Default repo root: the main checkout (which may differ from the script
# location when the script lives inside a git worktree). Try to resolve
# the main repo root from the current directory; fall back to the script
# directory.
DEFAULT_REPO_ROOT="${PWD}"
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    # Resolve the MAIN checkout root from the common git dir
    COMMON_DIR="$(git rev-parse --git-common-dir 2>/dev/null)"
    if [[ -n "$COMMON_DIR" ]]; then
        if [[ "$COMMON_DIR" == /* ]]; then
            MAIN_ROOT="$(dirname "$COMMON_DIR")"
        else
            TOPLEVEL="$(git rev-parse --show-toplevel 2>/dev/null)"
            COMMON_ABS="${TOPLEVEL}/${COMMON_DIR}"
            MAIN_ROOT="$(cd "${COMMON_ABS}" && cd .. && pwd)"
        fi
        if [[ -d "$MAIN_ROOT/.git" || -f "$MAIN_ROOT/.git" ]]; then
            DEFAULT_REPO_ROOT="$MAIN_ROOT"
        fi
    fi
fi
REPO_ROOT="${DEFAULT_REPO_ROOT}"

# Parse arguments
JSON_OUTPUT=false
FORCE=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --json)
            JSON_OUTPUT=true
            shift
            ;;
        --repo-root)
            REPO_ROOT="$2"
            shift 2
            ;;
        --help)
            cat <<EOF
Usage: $(basename "$0") [--json] [--repo-root PATH]

Periodic hygiene check for git stash and worktree state.

Options:
  --json         Output results in JSON format
  --repo-root    Path to the repository root (default: script location)
  --help         Show this help message

Environment:
  HYGIENE_PACK_GARBAGE_MAX_MB
      Warn when total stale pack garbage exceeds this size in MiB
      (default: 256).
  HYGIENE_PACK_GARBAGE_MIN_AGE_SECONDS
      Minimum age in seconds before a pack file (tmp_pack_*, tmp_idx_*,
      pack-*.tmp or a fetch-pack *.keep) counts as stale (default: 3600,
      so an in-flight pack is ignored).

Exit codes:
  0  — OK (no issues)
  1  — Warnings (orphaned stashes or dirty checkouts)
  2  — Error
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

# ── Helper functions ───────────────────────────────────────────────

warn_json() {
    # Emit a warning entry in JSON format
    echo "{\"type\":\"warning\",\"message\":\"$1\"}"
}

error_json() {
    echo "{\"type\":\"error\",\"message\":\"$1\"}"
}

# ── Check 1: Orphaned stashes ─────────────────────────────────────

check_orphaned_stashes() {
    local stash_list
    stash_list="$(git stash list 2>/dev/null || echo "")"
    
    if [[ -z "$stash_list" ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo "{\"check\":\"orphaned_stashes\",\"status\":\"ok\",\"count\":0}"
        else
            echo "✓ No stashes found."
        fi
        return 0
    fi

    local total_stashes=0
    local orphaned_count=0
    local orphaned_entries=""
    
    while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        total_stashes=$((total_stashes + 1))
        
        # Extract work-item IDs from stash message
        local matched_ids
        matched_ids=$(echo "$line" | grep -oP '[A-Z]+-[A-Za-z0-9]+' || true)
        
        if [[ -z "$matched_ids" ]]; then
            # No work-item IDs — orphaned
            orphaned_count=$((orphaned_count + 1))
            orphaned_entries="${orphaned_entries}  - ${line}\n"
        else
            # Check if any matched ID is an open work item
            local is_open=false
            for wid in $matched_ids; do
                local status
                status=$(wl show "$wid" --json 2>/dev/null | python3 -c "
                    import sys, json
                    try:
                        data = json.load(sys.stdin)
                        print(data.get('workItem', {}).get('status', ''))
                    except:
                        print('')
                " || echo "")
                
                if [[ "$status" == "open" || "$status" == "in-progress" || "$status" == "in_progress" || "$status" == "blocked" ]]; then
                    is_open=true
                    break
                fi
            done
            
            if [[ "$is_open" == "false" ]]; then
                orphaned_count=$((orphaned_count + 1))
                orphaned_entries="${orphaned_entries}  - ${line}\n"
            fi
        fi
    done <<< "$stash_list"
    
    if [[ "$orphaned_count" -gt 0 ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            # Build a proper JSON array of entry lines via python (safe encoding)
            local entries_json
            entries_json="$(printf '%b' "$orphaned_entries" | python3 -c '
import sys, json
lines = [l.strip() for l in sys.stdin if l.strip()]
print(json.dumps(lines))
')"
            echo "{\"check\":\"orphaned_stashes\",\"status\":\"warning\",\"total\":${total_stashes},\"orphaned\":${orphaned_count},\"entries\":${entries_json}}"
        else
            echo "⚠ ${orphaned_count} orphaned stash(es) of ${total_stashes} total:"
            echo -e "$orphaned_entries"
        fi
        return 1
    else
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo "{\"check\":\"orphaned_stashes\",\"status\":\"ok\",\"total\":${total_stashes},\"orphaned\":0}"
        else
            echo "✓ All ${total_stashes} stash(es) matched to open work items."
        fi
        return 0
    fi
}

# ── Check 2: Dirty main checkout ──────────────────────────────────

check_dirty_checkout() {
    local status_output
    status_output="$(git status --porcelain=v1 -b 2>/dev/null || echo "")"
    
    local dirty_files=()
    while IFS= read -r line; do
        # Skip branch info
        [[ "$line" == "##"* ]] && continue
        # Skip .worklog/ changes
        local file_path="${line:3}"
        file_path="$(echo "$file_path" | sed 's/^ *//')"
        [[ "$file_path" == .worklog/* ]] && continue
        [[ -n "$file_path" ]] && dirty_files+=("$file_path")
    done <<< "$status_output"
    
    if [[ ${#dirty_files[@]} -gt 0 ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            local files_json="["
            local first=true
            for f in "${dirty_files[@]}"; do
                if [[ "$first" == "true" ]]; then
                    first=false
                else
                    files_json+=","
                fi
                files_json+="\"$(echo "$f" | sed 's/"/\\"/g')\""
            done
            files_json+="]"
            echo "{\"check\":\"dirty_checkout\",\"status\":\"warning\",\"dirty_files\":${files_json}}"
        else
            echo "⚠ Dirty main checkout (${#dirty_files[@]} file(s) outside .worklog/):"
            for f in "${dirty_files[@]}"; do
                echo "  - $f"
            done
            echo "  Note: This blocks worktree creation but may be stale."
        fi
        return 1
    else
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo "{\"check\":\"dirty_checkout\",\"status\":\"ok\"}"
        else
            echo "✓ Main checkout is clean (no uncommitted changes outside .worklog/)."
        fi
        return 0
    fi
}

# ── Check 3: Orphaned worktrees ───────────────────────────────────

check_orphaned_worktrees() {
    local worktrees
    worktrees="$(git worktree list 2>/dev/null || echo "")"
    
    # Check for worktrees in .worklog/worktrees that reference deleted branches
    local orphaned_wt=""
    local wt_count=0
    
    while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        wt_count=$((wt_count + 1))
        
        # Extract worktree path
        local wt_path
        wt_path="$(echo "$line" | awk '{print $1}')"
        
        # The branch is in the third column, in brackets: [branch]
        # Format: <path> <HEAD> [<branch>]
        local branch
        branch="$(echo "$line" | grep -o '\[[^]]*\]' | tr -d '[]' || true)"
        
        if [[ -n "$branch" ]]; then
            if ! git show-ref --verify --quiet "refs/heads/$branch" 2>/dev/null; then
                orphaned_wt="${orphaned_wt}  - ${wt_path} (branch ${branch} deleted)\n"
            fi
        fi
    done <<< "$worktrees"
    
    if [[ -n "$orphaned_wt" ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo "{\"check\":\"orphaned_worktrees\",\"status\":\"warning\",\"count\":${wt_count},\"orphaned\":[${orphaned_wt}]}"
        else
            echo "⚠ ${wt_count} worktree(s) found, some with deleted branches:"
            echo -e "$orphaned_wt"
        fi
        return 1
    else
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo "{\"check\":\"orphaned_worktrees\",\"status\":\"ok\",\"count\":${wt_count}}"
        else
            echo "✓ All ${wt_count} worktree(s) have valid branches."
        fi
        return 0
    fi
}

# ── Check 7: Stale (debris) worktrees (WL-0MWQLHDOS006CAIH) ──────────
#
# `check_orphaned_worktrees` above only reports trees whose BRANCH was
# deleted. Three further classes of debris make `implement.py`'s placement
# guards refuse a CLEAN epic child until an operator removes them by hand:
#
#   1. registered worktrees OUTSIDE the repository's worktree root
#      (`.worklog/worktrees/`) — `/tmp` scratch trees and ad-hoc manual
#      checks that were never removed;
#   2. worktrees whose OWNING work item is terminal (`in_review`,
#      `completed`, `done`, `deleted`) — a finished item's session is over, so
#      its leftover tree can never be raced;
#   3. worktrees under the root whose directory name CARRIES a work-item id
#      that `wl show` reports as missing (`unresolved_owner`) — the owning
#      item exists in no worklog, so the guard stays fail-closed and the tree
#      would otherwise be invisible debris (WL-0MWQXEMY10055KK3).
#
# Reporting only, never destructive: the remedy is printed for the operator to
# run (`git worktree remove <path> && git worktree prune`). The finding is a
# NOTICE, not a warning: this check never raises the script's exit code, so
# every pre-existing check keeps its exit-code and warning semantics
# (a checkout may legitimately carry a registered tree outside the root, e.g.
# a manual experiment). FAIL-OPEN: only a definitive "not found" answer
# classifies a tree as unresolved. A worklog that cannot answer at all — no
# `wl`, a timeout, or unreadable output — and an untagged directory name
# report nothing rather than guessing.

check_debris_worktrees() {
    local json_flag=false
    [[ "$JSON_OUTPUT" == "true" ]] && json_flag=true

    # The inline python owns both the detection and the formatting, so the
    # JSON shape lives in one place. It always exits 0: the finding is
    # reported, never escalated (see the contract above).
    if python3 - "$REPO_ROOT" "$json_flag" "$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd)" <<'PY'
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

repo_root = Path(sys.argv[1]).resolve()
json_flag = sys.argv[2] == "true"
framework_root = Path(sys.argv[3])
CHECK = "debris_worktrees"
WORKTREE_ROOT = repo_root / ".worklog" / "worktrees"
REMEDY = "git worktree remove <path> && git worktree prune"
ITEM_RE = re.compile(
    r"^(?:wl|audit-exec)-(?P<id>[A-Z][A-Z0-9]{1,9}-[A-Z0-9]{2,})(?:-|$)"
)
TERMINAL = {"in_review", "completed", "done", "deleted"}


def report(status, **fields):
    if json_flag:
        print(json.dumps({"check": CHECK, "status": status, **fields}))
    elif status == "ok":
        print("✓ No stale worktrees (every registered tree belongs to a live work item).")
    else:
        outside = fields.get("outside_root", [])
        terminal = fields.get("terminal_owner", [])
        unresolved = fields.get("unresolved_owner", [])
        total = len(outside) + len(terminal) + len(unresolved)
        print(
            f"ℹ {total} stale worktree(s) that no longer "
            "belong to a live work item:"
        )
        for entry in outside:
            print(
                f"  - {entry['path']} (outside the repository's worktree "
                f"root {entry['worktree_root']})"
            )
        for entry in terminal:
            print(
                f"  - {entry['path']} (owning work item "
                f"{entry['work_item']} is {entry['status']})"
            )
        for entry in unresolved:
            print(
                f"  - {entry['path']} (owning work item "
                f"{entry['work_item']} does not resolve)"
            )
        print("  Prune them (operator decision, never automatic):")
        for entry in outside + terminal + unresolved:
            print(f"    git worktree remove {entry['path']} && git worktree prune")


def registered_worktrees():
    """Registered worktrees of *repo_root*, excluding the one we run in."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    paths = [
        Path(line[len("worktree "):]).resolve()
        for line in proc.stdout.splitlines()
        if line.startswith("worktree ")
    ]
    # ``git worktree list`` names the worktree in use first; the main checkout
    # is never debris.
    return [path for path in paths[1:] if path != repo_root]


def wl_show(item_id):
    """Resolve a work item and classify the outcome.

    Returns ``(state, item)`` where *state* is one of:

    * ``"resolved"`` — the worklog returned exactly this item;
    * ``"missing"`` — the worklog ran and definitively reported the item as
      not found, so the tree is reportable ``unresolved_owner`` debris;
    * ``"unknown"`` — the lookup could not be completed (no ``wl``, a
      timeout, or unreadable output). The caller reports nothing rather than
      guessing (fail-open).
    """
    cmd = ["wl", "show", item_id, "--json"]
    try:
        sys.path.insert(0, str(framework_root))
        from shared.status_lifecycle import resolve_worklog_flags

        cmd[1:1] = resolve_worklog_flags(cmd)
    except Exception:
        pass
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, cwd=str(repo_root)
        )
    except Exception:
        return "unknown", {}
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        data = None
    if proc.returncode == 0:
        if isinstance(data, dict):
            item = data.get("workItem", data)
            if isinstance(item, dict) and str(item.get("id", "")) == item_id:
                return "resolved", item
        return "unknown", {}
    # A non-zero exit is only a definitive "missing" when the worklog says so;
    # any other failure stays unknown and is never reported as debris.
    if isinstance(data, dict) and data.get("success") is False:
        if "not found" in str(data.get("error", "")).lower():
            return "missing", {}
    return "unknown", {}


outside = []
inside = []
for path in registered_worktrees():
    if not (path == WORKTREE_ROOT or WORKTREE_ROOT in path.parents):
        outside.append({"path": str(path), "worktree_root": str(WORKTREE_ROOT)})
        continue
    match = ITEM_RE.match(path.name)
    if match is None:
        continue
    inside.append((path, match.group("id")))

# The lookup is one ``wl`` subprocess per owned tree, so they run
# concurrently: a checkout with a few dozen leftover trees must not turn a
# hygiene check into a multi-second stall.
terminal = []
unresolved = []
if inside:
    with ThreadPoolExecutor(max_workers=8) as pool:
        resolved = list(pool.map(lambda entry: wl_show(entry[1]), inside))
    for (path, item_id), (state, item) in zip(inside, resolved):
        if state == "resolved":
            status = str(item.get("status", ""))
            if status in TERMINAL:
                terminal.append(
                    {"path": str(path), "work_item": item_id, "status": status}
                )
        elif state == "missing":
            unresolved.append({"path": str(path), "work_item": item_id})

if outside or terminal or unresolved:
    report(
        "notice",
        outside_root=outside,
        terminal_owner=terminal,
        unresolved_owner=unresolved,
        remedy=REMEDY,
    )
else:
    report(
        "ok",
        outside_root=[],
        terminal_owner=[],
        unresolved_owner=[],
        remedy=REMEDY,
    )
raise SystemExit(0)
PY
    then
        return 0
    fi
    return 1
}

# ── Check 3b: audit execution worktrees (SA-0MXL2DU2X0076MVO) ────────────
#
# Every audit runs its F3 suite in a throwaway ``audit-exec-<id>`` worktree
# under ``.worklog/worktrees/`` and removes it on every *normal* exit path.
# A SIGKILLed or rc=124-timed-out audit never reaches that teardown, so the
# worktree and its ``git worktree`` registration persist — and
# ``git worktree prune`` cannot clear them because the directory still
# exists. Measured 2026-12-12: 18 such orphans, 391 MB, all still registered.
#
# The audit runner now reaps them at audit start when it can prove the owning
# audit is dead (dead PID in the sidecar owner marker) or when the directory
# is older than its bounded age, and it reports the decisions on stderr.
# This check reports what is left — count, size and each path — so the
# accumulation is visible and the operator can remove a leftover explicitly.
# Reporting only: the notice never changes this script's exit code, so every
# other check keeps its warning semantics.

check_audit_exec_worktrees() {
    local json_flag=false
    [[ "$JSON_OUTPUT" == "true" ]] && json_flag=true

    # The inline python owns both detection and formatting, so the JSON shape
    # lives in one place. It always exits 0 (reporting only, never escalated).
    if python3 - "$REPO_ROOT" "$json_flag" <<'PY'
import json
import sys
from pathlib import Path

repo_root = Path(sys.argv[1]).resolve()
json_flag = sys.argv[2] == "true"
CHECK = "audit_exec_worktrees"
PREFIX = "audit-exec-"
WORKTREE_ROOT = repo_root / ".worklog" / "worktrees"
REMEDY = "git worktree remove <path> && git worktree prune"


def human_size(count):
    value = float(count)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def entry_size(path):
    """On-disk footprint of the checkout, never following symlinks.

    A worktree links the host ``node_modules`` (a symlink, not a copy), so
    following it would report gigabytes that the worktree does not own.
    """
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_symlink():
                continue
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


entries = []
if WORKTREE_ROOT.is_dir():
    for child in sorted(WORKTREE_ROOT.iterdir()):
        try:
            if child.name.startswith(PREFIX) and child.is_dir() \
                    and not child.is_symlink():
                entries.append({"path": str(child), "bytes": entry_size(child)})
        except OSError:
            continue

total_bytes = sum(entry["bytes"] for entry in entries)
if json_flag:
    print(json.dumps({
        "check": CHECK,
        "status": "notice" if entries else "ok",
        "count": len(entries),
        "total_bytes": total_bytes,
        "entries": entries,
        "remedy": REMEDY,
    }))
elif entries:
    print(
        f"ℹ {len(entries)} audit-exec-* execution worktree(s), "
        f"{human_size(total_bytes)} total:"
    )
    for entry in entries:
        print(f"  - {entry['path']} ({human_size(entry['bytes'])})")
    print(
        "  Reaped automatically at audit start once the owning audit is "
        "provably dead or the checkout is older than a day."
    )
    print(f"  Remove a leftover explicitly (operator decision): {REMEDY}")
else:
    print("✓ No audit-exec-* execution worktrees.")
raise SystemExit(0)
PY
    then
        return 0
    fi
    return 1
}

# ── Check 4: Main-checkout finish lock (WL-0MVPADZ1Z000FOSG AC5) ────────

check_main_checkout_lock() {
    local lock_file="${REPO_ROOT}/.worklog/locks/main-checkout.lock"
    if [[ ! -f "$lock_file" ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"main_checkout_lock","status":"ok"}'
        else
            echo "✓ No finish holds the main-checkout lock."
        fi
        return 0
    fi

    # Probe: a non-blocking flock on a fresh fd succeeds only when nobody
    # holds the lock. The subshell's fd closes on exit, releasing the probe.
    if ( exec 9<>"$lock_file" && flock -n 9 ) 2>/dev/null; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"main_checkout_lock","status":"ok"}'
        else
            echo "✓ Main-checkout lock file exists but is free."
        fi
        return 0
    fi

    local holder="unknown (lock file present but no holder metadata)"
    holder="$(python3 - "$lock_file" <<'PY' 2>/dev/null || echo "$holder"
import json, sys
path = sys.argv[1]
try:
    data = json.load(open(path, encoding='utf-8'))
except Exception:
    print('unknown (lock file present but no holder metadata)')
    raise SystemExit(0)
parts = []
wid = data.get('work_item_id')
parts.append(f'work item {wid}' if wid else 'unknown work item')
if data.get('pid'):
    parts.append(f"pid {data['pid']}")
if data.get('started_at'):
    parts.append(f"started {data['started_at']}")
if data.get('repo_root'):
    parts.append(f"repo {data['repo_root']}")
if data.get('host'):
    parts.append(f"host {data['host']}")
print(', '.join(parts))
PY
)"

    if [[ "$JSON_OUTPUT" == "true" ]]; then
        echo "{\"check\":\"main_checkout_lock\",\"status\":\"warning\",\"lock_path\":\"$lock_file\",\"holder\":\"$(echo "$holder" | sed 's/["\\]/\\&/g')\"}"
    else
        echo "⚠ Main-checkout lock is HELD: $holder"
        echo "  Lock file: $lock_file"
        echo "  Only one implement.py finish may operate on a shared main checkout."
    fi
    return 1
}

# ── Check 5: Tracked-file deletions in the main checkout (AC6) ────────────

check_tracked_deletions() {
    local status_output
    status_output="$(git status --porcelain=v1 2>/dev/null || echo "")"

    local deletions=()
    while IFS= read -r line; do
        [[ -z "$line" || "$line" == "##"* ]] && continue
        local code="${line:0:2}"
        local file_path="${line:3}"
        file_path="$(echo "$file_path" | sed 's/^ *//') "
        file_path="$(echo "$file_path" | sed 's/ -> .*//' | sed 's/ *$//')"
        [[ -z "$file_path" || "$file_path" == .worklog/* ]] && continue
        if [[ "$code" == *D* ]]; then
            deletions+=("$file_path")
        fi
    done <<< "$status_output"

    if [[ ${#deletions[@]} -gt 0 ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            local deletions_json="["
            local first=true
            for f in "${deletions[@]}"; do
                if [[ "$first" == "true" ]]; then
                    first=false
                else
                    deletions_json+=","
                fi
                deletions_json+="\"$(echo "$f" | sed 's/"/\\"/g')\""
            done
            deletions_json+="]"
            echo "{\"check\":\"tracked_deletions\",\"status\":\"warning\",\"deletions\":${deletions_json}}"
        else
            echo "⚠ Tracked-file deletions in the main checkout (${#deletions[@]}):"
            for f in "${deletions[@]}"; do
                echo "  - $f"
            done
            echo "  Recovery: git checkout -- <path> (or git restore <path>) in the main checkout."
        fi
        return 1
    else
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"tracked_deletions","status":"ok"}'
        else
            echo "✓ No tracked-file deletions in the main checkout."
        fi
        return 0
    fi
}

# ── Check 7: Stale pack garbage and stale fetch-pack keeps ─────────────
#
# Interrupted pack operations (killed pushes, `wl` worktree teardown) leave
# `tmp_pack_*`/`tmp_idx_*`/`pack-*.tmp` debris in `.git/objects/pack`, and
# stale `fetch-pack` `*.keep` files pin packs so `git gc` cannot consolidate
# them. Reporting only: nothing is ever deleted or modified. Staleness is
# age-based (`HYGIENE_PACK_GARBAGE_MIN_AGE_SECONDS`, default 3600) so an
# in-flight pack is never mistaken for garbage; total stale bytes above
# `HYGIENE_PACK_GARBAGE_MAX_MB` (default 256) warn and raise overall_exit.
# FAIL-OPEN: a missing or unreadable pack directory, or a failed
# `git count-objects`, yields a `skipped` result and never changes the exit
# code.

check_pack_garbage() {
    if ! command -v python3 >/dev/null 2>&1; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"pack_garbage","status":"skipped","reason":"python3 not available"}'
        else
            echo "– Pack-garbage check skipped (python3 not available)."
        fi
        return 0
    fi

    local json_flag=false
    [[ "$JSON_OUTPUT" == "true" ]] && json_flag=true

    local rc=0
    python3 - "$REPO_ROOT" "$json_flag" <<'PY' || rc=$?
import json
import os
import subprocess
import sys
import time
from pathlib import Path

repo_root, json_flag = sys.argv[1], sys.argv[2] == "true"
CHECK = "pack_garbage"


def emit(payload, text_lines, code):
    if json_flag:
        print(json.dumps(payload))
    else:
        for line in text_lines:
            print(line)
    raise SystemExit(code)


def skipped(reason):
    emit(
        {"check": CHECK, "status": "skipped", "reason": reason},
        [f"– Pack-garbage check skipped ({reason})."],
        0,
    )


def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


# Fail-open: a failed `git count-objects` is a skipped check, not a warning.
try:
    counted = subprocess.run(
        ["git", "count-objects", "-v"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
except Exception as exc:  # noqa: BLE001 - fail-open probe
    skipped(f"git count-objects failed: {exc}")
if counted.returncode != 0:
    skipped("git count-objects failed")

max_mb = env_int("HYGIENE_PACK_GARBAGE_MAX_MB", 256)
min_age = env_int("HYGIENE_PACK_GARBAGE_MIN_AGE_SECONDS", 3600)
threshold_bytes = max_mb * 1024 * 1024

pack_dir = Path(repo_root) / ".git" / "objects" / "pack"
if not pack_dir.is_dir():
    skipped("pack directory missing")
try:
    candidates = list(pack_dir.iterdir())
except OSError as exc:
    skipped(f"pack directory unreadable: {exc}")

now = time.time()
garbage = []  # (path, size)
pinned = []  # (path, size, first_line)
for entry in candidates:
    try:
        if not entry.is_file():
            continue
        stat = entry.stat()
    except OSError:
        continue
    if now - stat.st_mtime < min_age:
        continue
    name = entry.name
    if (
        name.startswith("tmp_pack_")
        or name.startswith("tmp_idx_")
        or (name.startswith("pack-") and name.endswith(".tmp"))
    ):
        garbage.append((entry, stat.st_size))
    elif name.endswith(".keep"):
        first_line = ""
        try:
            with open(entry, encoding="utf-8", errors="replace") as handle:
                first_line = handle.readline().strip()
        except OSError:
            pass
        pinned.append((entry, stat.st_size, first_line))

garbage_bytes = sum(size for _, size in garbage)
pinned_bytes = sum(size for _, size, _ in pinned)
total_stale_bytes = garbage_bytes + pinned_bytes
remedy = (
    "Confirm no pack operation is running (pgrep -af 'git|wl'), then reclaim "
    "with 'git gc --prune=now' or remove the stale files. Prevention: the "
    "sibling ContextHub items on killed pushes and 'wl' worktree teardown "
    "leaving temp packs address the cause."
)
payload = {
    "check": CHECK,
    "garbage": len(garbage),
    "size_garbage_bytes": garbage_bytes,
    "entries": [str(path) for path, _ in garbage],
    "pinned_packs": {
        "count": len(pinned),
        "size_bytes": pinned_bytes,
        "entries": [str(path) for path, _, _ in pinned],
        "details": [
            {"path": str(path), "first_line": first_line}
            for path, _, first_line in pinned
        ],
    },
}

if total_stale_bytes > threshold_bytes:
    payload["status"] = "warning"
    payload["remedy"] = remedy
    all_paths = [str(path) for path, _ in garbage] + [
        str(path) for path, _, _ in pinned
    ]
    lines = [
        f"⚠ Stale git pack garbage: {len(garbage)} garbage file(s) "
        f"({garbage_bytes} B), {len(pinned)} stale kept pack(s) "
        f"({pinned_bytes} B); total {total_stale_bytes} B exceeds "
        f"{max_mb} MB:"
    ]
    for path in all_paths[:10]:
        lines.append(f"  - {path}")
    if len(all_paths) > 10:
        lines.append(f"  … and {len(all_paths) - 10} more")
    for path, _, first_line in pinned:
        if first_line:
            lines.append(f"  keep {path}: {first_line}")
    lines.append(f"  Remedy: {remedy}")
    emit(payload, lines, 10)

payload["status"] = "ok"
emit(payload, ["✓ No stale pack garbage above threshold."], 0)
PY
    if [[ "$rc" -eq 10 ]]; then
        return 1
    fi
    if [[ "$rc" -ne 0 ]]; then
        # Fail-open: an execution failure never fails hygiene.
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"pack_garbage","status":"skipped","reason":"check execution failed"}'
        else
            echo "– Pack-garbage check skipped (execution failed)."
        fi
    fi
    return 0
}

# ── Check 6: Self-referential branch upstreams ─────────────────────────
# `branch.<name>.remote = "."` on a long-lived branch (dev/main) makes a
# plain `git pull` a silent no-op: it fetches from the same repository and
# changes nothing, leaving the machine on stale skills and stale worklog data
# (SA-0MVX1M6HH004YPX2). The detection module is consumed from this
# framework's own skill tree (not the checked repo's), so `--repo-root` can
# point at any project. FAIL-OPEN by design (AC3): a missing module, a
# non-repo target or a git failure is reported as `skipped`, never as an
# error, and nothing is ever rewritten — repair stays an explicit operator
# action (`--fix`).

check_self_referential_upstream() {
    local detection
    detection="$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd)/skill/shared/self_referential_upstream.py"
    if [[ ! -f "$detection" ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"self_referential_upstream","status":"skipped","reason":"detection module not present"}'
        else
            echo "– Self-referential-upstream check skipped (detection module not present)."
        fi
        return 0
    fi

    local json_flag=false
    [[ "$JSON_OUTPUT" == "true" ]] && json_flag=true

    # The inline python both detects and formats the finding, so the JSON
    # shape lives in one place. Exit 0 = no defect / skipped, 1 = defect.
    if python3 - "$detection" "$REPO_ROOT" "$json_flag" <<'PY'
import json
import sys
from pathlib import Path

detection_path, repo_root, json_flag = (
    sys.argv[1],
    sys.argv[2],
    sys.argv[3] == "true",
)
CHECK = "self_referential_upstream"


def report(status, **fields):
    if json_flag:
        payload = {"check": CHECK, "status": status, **fields}
        print(json.dumps(payload))
    elif status == "skipped":
        print(f"– {CHECK.replace('_', ' ')}: skipped ({fields.get('reason', '')})")
    elif status == "ok":
        print("✓ No self-referential upstreams on long-lived branches.")
    else:
        defects = fields.get("defects", [])
        print(
            f"⚠ {len(defects)} long-lived branch(es) track themselves — "
            "`git pull` is a silent no-op:"
        )
        for finding in defects:
            print(f"  - {finding['branch']}: {finding['message']}")
        print(
            "  Repair (explicit, never automatic): "
            "python3 skill/shared/self_referential_upstream.py --fix"
        )


sys.path.insert(0, str(Path(detection_path).resolve().parents[1]))
try:
    from shared.self_referential_upstream import (
        detect_self_referential_upstreams as _detect,
    )
except Exception as exc:  # fail-open: an unavailable checker is a skip
    report("skipped", reason=f"detection unavailable: {exc}")
    raise SystemExit(0)

try:
    # Worktree branches are reported as ``expected``; only ``defect`` findings
    # are the machine-wide breakage this check warns about.
    found = [
        finding
        for finding in _detect(repo_root)
        if finding.get("type") == "defect"
    ]
except Exception as exc:  # fail-open: git/repo errors never fail hygiene
    report("skipped", reason=f"detection unavailable: {exc}")
    raise SystemExit(0)

if found:
    report("warning", defect_count=len(found), defects=found)
    raise SystemExit(1)
report("ok")
raise SystemExit(0)
PY
    then
        return 0
    fi
    return 1
}

# ── Check 8: Stale future startOn holds (SA-0MWW2NW5A000LO4E) ─────────────
#
# A future `startOn` is a scheduling hold: `wl list` / `wl next` exclude the
# item by default, so an abandoned hold hides work until its date arrives.
# `scripts/check_start_on_holds.py` reports a future hold that either exceeds
# a horizon (default 90 days) or records no clearing condition
# (`startOn clearing condition:` marker).
#
# FAIL-OPEN: an empty, missing or unreadable worklog store reports `skipped`
# inside the script and exits 0, so this never fails a build whose store is
# unavailable. A finding exits 1 and raises `overall_exit`, matching the
# other warning checks. Reporting only — no hold is ever corrected here.

check_start_on_holds() {
    local check_script
    check_script="$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd)/scripts/check_start_on_holds.py"
    if [[ ! -f "$check_script" ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"start_on_holds","status":"skipped","reason":"check script not present"}'
        else
            echo "– startOn-hold check skipped (check script not present)."
        fi
        return 0
    fi

    local json_flag=()
    [[ "$JSON_OUTPUT" == "true" ]] && json_flag=(--json)

    if python3 "$check_script" --repo-root "$REPO_ROOT" "${json_flag[@]}"; then
        return 0
    else
        local rc=$?
        # 1 = stale holds reported (a warning); anything else is an execution
        # failure, which stays a fail-open skip so hygiene never hard-fails.
        if [[ "$rc" -eq 1 ]]; then
            return 1
        fi
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"start_on_holds","status":"skipped","reason":"check execution failed"}'
        else
            echo "– startOn-hold check skipped (execution failed)."
        fi
        return 0
    fi
}

# ── Check 9: Claim drift (SA-0MXQ494MI000JBS8) ────────────────────────────
#
# Reports (a) in-progress items with a dispatcher-family assignee, older than
# the threshold (default 30 minutes), with no matching live herdr pane and no
# live claim lock, and (b) non-terminal assignees with no dispatch/start
# comment trace. `scripts/check_claim_drift.py` does the work and fails open
# on an unreadable store (exit 0) or an unavailable pane inventory.
# Reporting only — no claim is ever released here.

check_claim_drift() {
    local check_script
    check_script="$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd)/scripts/check_claim_drift.py"
    if [[ ! -f "$check_script" ]]; then
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"claim_drift","status":"skipped","reason":"check script not present"}'
        else
            echo "– claim-drift check skipped (check script not present)."
        fi
        return 0
    fi

    local json_flag=()
    [[ "$JSON_OUTPUT" == "true" ]] && json_flag=(--json)

    if python3 "$check_script" --repo-root "$REPO_ROOT" "${json_flag[@]}"; then
        return 0
    else
        local rc=$?
        # 1 = drift findings reported (a warning); anything else is an
        # execution failure, which stays a fail-open skip.
        if [[ "$rc" -eq 1 ]]; then
            return 1
        fi
        if [[ "$JSON_OUTPUT" == "true" ]]; then
            echo '{"check":"claim_drift","status":"skipped","reason":"check execution failed"}'
        else
            echo "– claim-drift check skipped (execution failed)."
        fi
        return 0
    fi
}

# ── Main ──────────────────────────────────────────────────────────

cd "$REPO_ROOT"

if ! git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
    error_json "Not a git repository at ${REPO_ROOT}"
    exit 2
fi

overall_exit=0

# Run checks
check_orphaned_stashes || overall_exit=1
check_dirty_checkout || overall_exit=1
check_orphaned_worktrees || overall_exit=1
check_debris_worktrees || overall_exit=1
check_audit_exec_worktrees || overall_exit=1
check_main_checkout_lock || overall_exit=1
check_tracked_deletions || overall_exit=1
check_pack_garbage || overall_exit=1
check_self_referential_upstream || overall_exit=1
check_start_on_holds || overall_exit=1
check_claim_drift || overall_exit=1

if [[ "$overall_exit" -ne 0 ]]; then
    if [[ "$JSON_OUTPUT" == "true" ]]; then
        # Emit a final summary line; the individual check JSON lines above
        # carry the detail.
        echo '{"check":"summary","status":"warning","message":"Hygiene check completed with warnings"}'
    else
        echo ""
        echo "Hygiene check completed with warnings."
        echo "Run 'wl list orphan' to find related work items."
        echo "Orphaned stashes should be triaged (restore-and-commit via work item, or delete if stale)."
    fi
fi

exit $overall_exit
