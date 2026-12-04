#!/usr/bin/env bash
# reconcile-unpushed-dev.sh — reconcile commits on local `dev` that `origin/dev`
# does not have (SA-0MWM8XZNI0028SRU).
#
# The main checkout's `dev` is expected to be a **known pushed tip**
# (`_resolve_start_base` in the implement skill relies on it). When a commit
# lands directly on `dev` in the main checkout, `implement.py start` refuses
# every new worktree until the ref is reconciled. This helper makes that
# reconciliation one step:
#
#   * it lists `origin/dev..dev` with the **owning work item(s)** parsed from
#     each commit subject;
#   * the default action is **push** (publish the commits — non-destructive);
#   * `--reset` opts into `git reset --hard origin/dev` (destructive: discards
#     the local commits) and always asks for explicit confirmation.
#
# Usage:
#   scripts/reconcile-unpushed-dev.sh                 # interactive (push default)
#   scripts/reconcile-unpushed-dev.sh --list          # list only, no action
#   scripts/reconcile-unpushed-dev.sh --push [--yes]  # publish the commits
#   scripts/reconcile-unpushed-dev.sh --reset [--yes] # discard the commits
#   scripts/reconcile-unpushed-dev.sh --json --list   # machine-readable listing
#
# Options:
#   --push        Publish local dev to origin/dev (the default action).
#   --reset       Reset local dev to origin/dev (destructive; asks first).
#   --list        Only list the unpushed commits; perform no action.
#   --yes         Assume "yes" for the action/confirmation (non-interactive).
#   --json        Emit a machine-readable JSON document.
#   -h, --help    Show this help.
#
# Safety:
#   * Only ever operates on `dev` (the protected integration branch is never
#     touched) and never force-pushes.
#   * `--reset` is destructive and refuses to run without confirmation or
#     `--yes`.
#   * Non-interactive invocations (no TTY) never act unless an action flag is
#     given explicitly, so a piped run is read-only by default.

set -uo pipefail

BRANCH="dev"

usage() {
    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
}

json_escape() {
    # Minimal JSON string escaper: backslash, quote, newlines, tabs.
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\t/\\t/g'
}

ACTION="interactive"
ASSUME_YES=0
JSON_OUTPUT=0

while [ $# -gt 0 ]; do
    case "$1" in
        --push) ACTION="push" ;;
        --reset) ACTION="reset" ;;
        --list) ACTION="list" ;;
        --yes|-y) ASSUME_YES=1 ;;
        --json) JSON_OUTPUT=1 ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "reconcile-unpushed-dev: unknown argument: $1" >&2
            echo "Run with --help for usage." >&2
            exit 2
            ;;
    esac
    shift
done

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || {
    echo "reconcile-unpushed-dev: not inside a git work tree." >&2
    exit 2
}

# Fetch the published tip so the comparison is grounded on a current ref. A
# failed fetch fails open: compare against the last-known origin/dev (matching
# the offline fallback of `_resolve_start_base`).
git -C "$REPO_ROOT" fetch origin "$BRANCH" >/dev/null 2>&1 || {
    echo "reconcile-unpushed-dev: warning: 'git fetch origin $BRANCH' failed;" \
         "comparing against the last-known origin/$BRANCH." >&2
}

REMOTE_REF="refs/remotes/origin/$BRANCH"
if ! git -C "$REPO_ROOT" rev-parse --verify --quiet "$REMOTE_REF" >/dev/null 2>&1; then
    echo "reconcile-unpushed-dev: origin/$BRANCH does not resolve; nothing to reconcile." >&2
    exit 0
fi

# Collect `origin/dev..dev` commits: full sha, short sha, subject, owners.
COMMITS_SHA=()
COMMITS_SHORT=()
COMMITS_SUBJECT=()
COMMITS_OWNERS=()

while IFS=$'\x1f' read -r sha subject; do
    [ -n "$sha" ] || continue
    owners="$(printf '%s' "$subject" | grep -oE '[A-Z][A-Z0-9]{1,9}-[A-Z0-9]{2,}' | paste -sd ', ' - 2>/dev/null || true)"
    COMMITS_SHA+=("$sha")
    COMMITS_SHORT+=("$(printf '%s' "$sha" | cut -c1-12)")
    COMMITS_SUBJECT+=("$subject")
    COMMITS_OWNERS+=("$owners")
done < <(git -C "$REPO_ROOT" log --no-merges --format='%H%x1f%s' \
            "$REMOTE_REF..refs/heads/$BRANCH" 2>/dev/null)

COUNT=${#COMMITS_SHA[@]}

if [ "$COUNT" -eq 0 ]; then
    if [ "$JSON_OUTPUT" -eq 1 ]; then
        printf '{"branch":"%s","unpushed_count":0,"commits":[]}\n' "$BRANCH"
    else
        echo "✓ No unpushed commits on '$BRANCH' (origin/$BRANCH..$BRANCH is empty)."
    fi
    exit 0
fi

# ── Listing ────────────────────────────────────────────────────────────────
render_listing() {
    echo "Unpushed commits on '$BRANCH' (origin/$BRANCH..$BRANCH): $COUNT"
    echo
    local i
    for i in "${!COMMITS_SHA[@]}"; do
        printf '  %s  %s\n' "${COMMITS_SHORT[$i]}" "${COMMITS_SUBJECT[$i]}"
        printf '              owning work item(s): %s\n' "${COMMITS_OWNERS[$i]:-<no work-item id>}"
    done
    echo
}

if [ "$JSON_OUTPUT" -eq 1 ]; then
    printf '{"branch":"%s","unpushed_count":%d,"commits":[' "$BRANCH" "$COUNT"
    local_first=1
    for i in "${!COMMITS_SHA[@]}"; do
        [ "$local_first" -eq 1 ] || printf ','
        local_first=0
        printf '{"sha":"%s","short_sha":"%s","subject":"%s","work_items":[' \
            "$(json_escape "${COMMITS_SHA[$i]}")" \
            "$(json_escape "${COMMITS_SHORT[$i]}")" \
            "$(json_escape "${COMMITS_SUBJECT[$i]}")"
        # Split owners on ', ' into a JSON array.
        IFS=',' read -ra owner_parts <<< "${COMMITS_OWNERS[$i]}"
        first_owner=1
        for owner in "${owner_parts[@]}"; do
            owner="$(printf '%s' "$owner" | sed 's/^ *//;s/ *$//')"
            [ -n "$owner" ] || continue
            [ "$first_owner" -eq 1 ] || printf ','
            first_owner=0
            printf '"%s"' "$(json_escape "$owner")"
        done
        printf ']}'
    done
    printf ']}\n'
fi

if [ "$ACTION" = "list" ]; then
    [ "$JSON_OUTPUT" -eq 1 ] || render_listing
    exit 0
fi

# ── Action: push (default) ─────────────────────────────────────────────────
do_push() {
    if ! git -C "$REPO_ROOT" push origin "refs/heads/$BRANCH:refs/heads/$BRANCH"; then
        echo "reconcile-unpushed-dev: push failed. Resolve the error and retry." >&2
        return 1
    fi
    echo "✓ Pushed $COUNT commit(s) from '$BRANCH' to origin/$BRANCH."
    return 0
}

# ── Action: reset (destructive) ────────────────────────────────────────────
do_reset() {
    if [ "$ASSUME_YES" -ne 1 ]; then
        if [ ! -t 0 ]; then
            echo "reconcile-unpushed-dev: refusing --reset without --yes on a" \
                 "non-interactive stdin (reset --hard discards commits)." >&2
            return 2
        fi
        printf "This will DISCARD the %d unpushed commit(s) above by resetting\n" "$COUNT" >&2
        printf "'%s' to origin/%s. Type 'reset' to confirm: " "$BRANCH" "$BRANCH" >&2
        read -r answer
        if [ "$answer" != "reset" ]; then
            echo "Aborted; nothing changed." >&2
            return 1
        fi
    fi
    if ! git -C "$REPO_ROOT" reset --hard "$REMOTE_REF"; then
        echo "reconcile-unpushed-dev: reset failed." >&2
        return 1
    fi
    echo "✓ Reset '$BRANCH' to origin/$BRANCH (discarded $COUNT commit(s))."
    return 0
}

case "$ACTION" in
    push)
        [ "$JSON_OUTPUT" -eq 1 ] || render_listing
        do_push
        exit $?
        ;;
    reset)
        [ "$JSON_OUTPUT" -eq 1 ] || render_listing
        do_reset
        exit $?
        ;;
    interactive)
        [ "$JSON_OUTPUT" -eq 1 ] || render_listing
        if [ ! -t 0 ]; then
            echo "Non-interactive stdin: listing only. Re-run with --push or" \
                 "--reset --yes to act." >&2
            exit 0
        fi
        printf "Action: [P]ush (default) / [r]eset --hard / [a]bort: "
        read -r choice
        case "${choice:-p}" in
            p|P|push|"") do_push; exit $? ;;
            r|R|reset) do_reset; exit $? ;;
            *) echo "Aborted; nothing changed."; exit 0 ;;
        esac
        ;;
esac
