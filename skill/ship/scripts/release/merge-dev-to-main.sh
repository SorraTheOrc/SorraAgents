#!/usr/bin/env bash
set -euo pipefail

# merge-dev-to-main.sh
# Canonical release merge script. Intended to be installed under the ship skill
# at <skill-dir>/scripts/release/merge-dev-to-main.sh. The wrapper
# skill/ship/scripts/run-release.js will invoke this script.
#
# Version numbering:
#   Before merging dev into main, this script automatically increments the
#   version, commits the change, and creates an annotated git tag (v<semver>)
#   on the merge commit. The tag is pushed to origin.
#
#   Version source (by convention, SA-0MVN2B0DJ00135W0): `package.json` when
#   present, else `pyproject.toml`'s `[project].version` — so Python-only repos
#   (no package.json) can be released through this pipeline too. The bumped
#   file is detected the same way and staged generically (VERSION_FILE).
#
# Derived version files:
#   After the dev merge, when package.json declares a `build` script, the
#   script runs the build and commits regenerated tracked files (e.g.
#   ContextHub src/version.ts) so they match the bumped version. This
#   *regeneration* step is non-fatal for its own purpose (committing derived
#   files). Submodule pointers the build advanced are restored to their
#   recorded commits, and any pin file the build rewrote to follow the advanced
#   commit is restored with them (SA-0MW6LOXBO0008706); the regeneration line
#   names the restored paths.
#
# Build gate:
#   A separate, *fatal* build/type-check assertion runs the repository's
#   build (`package.json` scripts.build) on the merged tree before tagging
#   (SA-0MWKQ5TXL005CLX5). The full-suite gate runs tests, and the test
#   runners transpile without type-checking, so a tree that does not build
#   could otherwise pass every gate; a build failure now blocks the release.
#   Repos without `scripts.build` are unaffected; SHIP_BUILD_SKIP=1 bypasses
#   (logged; not recommended).

# Resolve the directory where this script resides (used to find sibling scripts)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<EOF
Usage: $0 [--dry-run] [--force] [--work-item-id <id>] [--bump patch|minor|major]

Options:
  --dry-run       Show planned actions without mutating the live checkout or
                  branches (no fetch, branch, merge commit, tag, push or PR)
  --force         Merge the PR immediately without waiting for status checks
  --work-item-id  Worklog item id to record in logs (optional)
  --bump <type>   Version bump type: patch, minor, or major (default: patch).
                  The version in package.json (or pyproject.toml for
                  Python-only repos) is incremented before the merge.
  -h, --help      Show this help message
EOF
}

DRY_RUN=false
FORCE=false
WORK_ITEM=""
BUMP="patch"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --force)
      FORCE=true
      shift
      ;;
    --work-item-id)
      WORK_ITEM="$2"
      shift 2
      ;;
    --bump)
      BUMP="$2"
      if [[ ! "$BUMP" =~ ^(patch|minor|major)$ ]]; then
        echo "Error: --bump must be one of: patch, minor, major (got: $BUMP)" >&2
        exit 2
      fi
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown arg: $1" >&2
      usage
      exit 2
      ;;
  esac
done

command -v git >/dev/null 2>&1 || { echo "git not found in PATH" >&2; exit 1; }
command -v gh >/dev/null 2>&1 || { echo "gh (GitHub CLI) not found in PATH" >&2; exit 1; }

# Ensure we are in a git repository
if ! git rev-parse --show-toplevel >/dev/null 2>&1; then
  echo "Not in a git repository; this script must be run from a repository root or a worktree." >&2
  exit 1
fi

# ── Code Freeze marker (contract: WL-0MSBU4KMA004PKSR) ──────────────────────
# Set a Code Freeze marker for the duration of the release so implement skills
# refuse to start new implementation work. Cleared on every exit path (success,
# failure, abort, dry-run) via the EXIT trap. This is a fallback for when the
# run-release.js wrapper is bypassed; the wrapper sets/clears the same marker.
REPO_ROOT="$(git rev-parse --show-toplevel)"
FREEZE_MARKER="$REPO_ROOT/.worklog/code-freeze.json"
write_code_freeze_marker() {
  mkdir -p "$REPO_ROOT/.worklog"
  printf '{"active": true, "reason": "ship release in progress", "startedAt": "%s", "pid": %s}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$$" > "$FREEZE_MARKER"
}
clear_code_freeze_marker() {
  rm -f "$FREEZE_MARKER"
}
write_code_freeze_marker
trap clear_code_freeze_marker EXIT

# Ensure clean workspace unless dry-run
if [[ "$DRY_RUN" != "true" ]]; then
  if [[ -n "$(git status --porcelain)" ]]; then
    echo "Working tree is not clean; aborting." >&2
    exit 1
  fi
fi

# ── Worklog-ref gating ─────────────────────────────────────────────────--------
# Detect *dangerous* worklog refs and abort, so worklog data is never merged
# into main. Genuine orphans (no common ancestor with main/dev) would corrupt
# the worklog database for all users.
#
# The rule lives in exactly one place — release/worklog-ref-gate.sh — and is
# identical to the JS gate (check-worklog-refs.js) applied by the run-release.js
# wrapper moments earlier (SA-0MVO7XZAB0095R6F). Both exclude:
#   * remote-tracking mirror refs (refs/worklog/remotes/**), and
#   * any refs/worklog/* ref carrying the worklog data file
#     (.worklog/worklog-data.jsonl) — `wl sync` bookkeeping such as
#     refs/worklog/data, refs/worklog/fetched-check and
#     refs/worklog/tmp-reauthor,
# while still flagging orphan refs. Do NOT re-inline a name-based check here:
# the previous inline version only special-cased refs/worklog/data by name and
# aborted every release once `wl sync` created the other bookkeeping refs.
WORKLOG_REF_GATE="$SCRIPT_DIR/worklog-ref-gate.sh"
if [[ ! -f "$WORKLOG_REF_GATE" ]]; then
  # Fail closed: without the gate the release cannot verify that worklog data
  # refs are safe to ignore. The ship skill ships both scripts side by side, so
  # a missing sibling means a partial install/copy.
  echo "Error: worklog-ref gate not found at '$WORKLOG_REF_GATE'." >&2
  echo "release/worklog-ref-gate.sh ships alongside this script; install (or copy) both." >&2
  exit 1
fi
if ! bash "$WORKLOG_REF_GATE" "$REPO_ROOT"; then  echo "Error: Dangerous worklog refs detected under refs/worklog/. Aborting release to prevent accidental merge of worklog data into main." >&2
  echo "The worklog refs listed above are separate from regular branches and must not be merged into main." >&2
  exit 1
fi

# Release branch name (dry-run never creates it)
TIMESTAMP=$(date -u +%Y%m%d%H%M%S)
BRANCH="release/dev-to-main-$TIMESTAMP"

if [[ "$DRY_RUN" == "true" ]]; then
  # A dry run must not mutate the live checkout or branches: no fetch/prune
  # (remote-tracking refs), no branch creation and no checkout.
  echo "Dry-run: skipping fetch, release-branch creation and checkout (live checkout and branches left untouched)."
else
  # Fetch latest
  git fetch origin --prune

  # Create the branch from main (ensure we have latest main)
  git fetch origin main:refs/remotes/origin/main || true

  # Checkout a new branch from origin/main
  git checkout -b "$BRANCH" origin/main
fi

# ── Version bump (only on actual release, not dry-run) ──────────────
if [[ "$DRY_RUN" != "true" ]]; then
  BUMPS_SCRIPT="${SCRIPT_DIR}/bump-version.js"
  # Version-source convention (SA-0MVN2B0DJ00135W0): package.json when present,
  # else pyproject.toml's [project].version. The bump script resolves the same
  # way, so staging VERSION_FILE keeps the two in lockstep.
  VERSION_FILE=""
  if [[ -f package.json ]]; then
    VERSION_FILE="package.json"
  elif [[ -f pyproject.toml ]]; then
    VERSION_FILE="pyproject.toml"
  fi
  if [[ -f "$BUMPS_SCRIPT" ]]; then
    if [[ -z "$VERSION_FILE" ]]; then
      echo "Version bump failed. Neither package.json nor pyproject.toml was found at the repository root, so the release cannot determine a version source." >&2
      exit 1
    fi
    # Surface the bump script's own diagnostics instead of swallowing them, so
    # an unresolvable version source says exactly what to fix.
    BUMP_ERROR_LOG="$(mktemp)"
    NEW_VERSION=$(node "$BUMPS_SCRIPT" --bump "$BUMP" 2>"$BUMP_ERROR_LOG") || {
      echo "Version bump failed. Check that package.json or pyproject.toml declares a version (details below) and node is available." >&2
      sed 's/^/  /' "$BUMP_ERROR_LOG" >&2 || true
      rm -f "$BUMP_ERROR_LOG"
      exit 1
    }
    rm -f "$BUMP_ERROR_LOG"
    git add "$VERSION_FILE"
    git commit -m "Bump version to v${NEW_VERSION}"
    echo "Version bumped to v${NEW_VERSION} ($VERSION_FILE)"
  else
    echo "Warning: bump-version.js not found at $BUMPS_SCRIPT; skipping version bump." >&2
  fi
elif [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: version bump would be applied with --bump $BUMP"
fi

# ── Generate CHANGELOG.md (only on actual release) ─────────────────
# CHANGELOG_GENERATED records whether a release section was successfully
# produced AND committed. It gates the post-merge preservation guard below:
# a failed generation stays non-fatal (warn + continue), while a section that
# WAS generated must survive the dev merge (SA-0MVXY0VPC002B0MO).
CHANGELOG_GENERATED=0
CHANGELOG_MERGE_SCRIPT="${SCRIPT_DIR}/changelog-merge.js"
if [[ "$DRY_RUN" != "true" && -n "${NEW_VERSION:-}" ]]; then
  CHANGELOG_SCRIPT="${SCRIPT_DIR}/generate-changelog.js"
  if [[ -f "$CHANGELOG_SCRIPT" ]]; then
    if node "$CHANGELOG_SCRIPT" "$NEW_VERSION" 2>&1; then
      if [[ -f "$(git rev-parse --show-toplevel)/CHANGELOG.md" ]]; then
        git add "$(git rev-parse --show-toplevel)/CHANGELOG.md"
        git commit -m "Update CHANGELOG.md for v${NEW_VERSION}"
        CHANGELOG_GENERATED=1
        echo "CHANGELOG.md updated for v${NEW_VERSION}"
      fi
    else
      echo "Warning: CHANGELOG.md generation failed (continuing with release)" >&2
    fi
  fi
elif [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: CHANGELOG.md would be generated for v<version>"
fi

# Merge origin/dev into the release branch (dry-run never touches the checkout)
if [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: would merge origin/dev into $BRANCH (no merge commit created)"
elif git merge --no-ff origin/dev -m "Merge origin/dev into main (automated)"; then
  echo "Created merge commit on $BRANCH"
else
  # Auto-resolve CHANGELOG.md conflicts. The generated release section was
  # committed on the release branch BEFORE this merge (see the generation step
  # above), while dev carries its own top-of-file history (an `## Unreleased`
  # block and previously released sections). Taking dev's version wholesale
  # would silently discard the generated `## v<version>` section — the v0.1.23
  # regression (SA-0MVXY0VPC002B0MO). Start from dev's content, then re-insert
  # the generated section (changelog-merge.js) so both survive in the merged
  # tree; the post-merge guard below asserts it and aborts before tagging when
  # a generated section was lost.
  if git ls-files -u | grep -q 'CHANGELOG.md'; then
    echo "Resolving CHANGELOG.md merge conflict (keeping dev's content + generated release section)" >&2
    git checkout --theirs CHANGELOG.md
    if [[ -n "${NEW_VERSION:-}" && -f "$CHANGELOG_MERGE_SCRIPT" ]]; then
      OURS_FILE="$(mktemp)"
      MERGED_FILE="$(mktemp)"
      MERGE_ERR="$(mktemp)"
      # HEAD is still the release branch tip here (the merge is unresolved), so
      # it carries the generated section written by the generation step above.
      git show "HEAD:CHANGELOG.md" > "$OURS_FILE" 2>/dev/null || true
      if node "$CHANGELOG_MERGE_SCRIPT" merge --version "$NEW_VERSION" \
           --ours "$OURS_FILE" --theirs CHANGELOG.md > "$MERGED_FILE" 2>"$MERGE_ERR"; then
        cp "$MERGED_FILE" CHANGELOG.md
        sed 's/^/  /' "$MERGE_ERR" >&2 || true
      else
        echo "Warning: changelog-merge.js could not re-insert the generated release section; keeping dev's CHANGELOG.md (the guard below will abort if a section was generated)." >&2
        sed 's/^/  /' "$MERGE_ERR" >&2 || true
      fi
      rm -f "$OURS_FILE" "$MERGED_FILE" "$MERGE_ERR"
    else
      echo "Warning: changelog-merge.js not found at '$CHANGELOG_MERGE_SCRIPT'; taking dev's CHANGELOG.md (the guard below will abort if a section was generated)." >&2
    fi
    git add CHANGELOG.md
  fi
  # Auto-resolve version-file conflicts: keep the bumped release version
  # WITHOUT discarding dev-side changes to the version file. The old
  # `git checkout --ours` resolution took the release branch's file wholesale,
  # dropping every dev change made since main (scripts, fields, key order) —
  # not just the version line (SA-0MXCF749C003S2S5). resolve-version-conflict.js
  # takes dev's side of the merge and re-applies the bumped version via
  # bump-version.js's scoped writers; it covers both version sources
  # (package.json and pyproject.toml) and fails closed: on any error the file
  # is left unresolved and the check below aborts the merge.
  if [[ -n "${VERSION_FILE:-}" && -n "${NEW_VERSION:-}" ]] && git ls-files -u | grep -qF "$VERSION_FILE"; then
    echo "Resolving $VERSION_FILE merge conflict (dev's content + bumped v${NEW_VERSION})" >&2
    VERSION_RESOLVE_SCRIPT="${SCRIPT_DIR}/resolve-version-conflict.js"
    if [[ -f "$VERSION_RESOLVE_SCRIPT" ]] && node "$VERSION_RESOLVE_SCRIPT" --version-file "$VERSION_FILE" --version "$NEW_VERSION"; then
      git add "$VERSION_FILE"
    else
      echo "Error: could not auto-resolve the $VERSION_FILE conflict; leaving it unresolved for manual resolution." >&2
    fi
  fi
  if git ls-files -u | grep -q .; then
    echo "Merge failed; please resolve conflicts manually." >&2
    git status --short >&2
    exit 1
  fi
  if git merge --continue --no-edit 2>/dev/null || git commit -m "Merge origin/dev into main (automated, CHANGELOG resolved)"; then
    echo "Created merge commit on $BRANCH (with CHANGELOG resolution)"
  else
    echo "Merge failed; please resolve conflicts manually." >&2
    exit 1
  fi
fi

# ── CHANGELOG release-section guard (SA-0MVXY0VPC002B0MO) ──────────
# A release section that was successfully generated must survive the dev
# merge. If it is missing from the merged tree, abort BEFORE the tag is
# created: shipping without the section is exactly the v0.1.23 regression
# (the released tree had no `## v<version>` heading, so the Discord embed lost
# both the release focus and the release notes). A failed generation
# (CHANGELOG_GENERATED=0) is deliberately non-fatal — the guard only fires for
# a section that was actually generated.
if [[ "$CHANGELOG_GENERATED" == "1" && -n "${NEW_VERSION:-}" ]]; then
  if [[ -f "$CHANGELOG_MERGE_SCRIPT" ]]; then
    if ! GUARD_OUTPUT=$(node "$CHANGELOG_MERGE_SCRIPT" guard \
          --version "$NEW_VERSION" --generated 1 --file CHANGELOG.md 2>&1); then
      echo "ERROR: CHANGELOG.md lost the generated ## v${NEW_VERSION} section during the dev→main merge." >&2
      echo "  Aborting the release before tagging — the released tree would carry no release notes for v${NEW_VERSION}." >&2
      [[ -n "$GUARD_OUTPUT" ]] && printf '%s\n' "$GUARD_OUTPUT" | sed 's/^/  /' >&2
      echo "  Recover the section from the release branch (git show 'HEAD:CHANGELOG.md') and re-run the release." >&2
      exit 1
    fi
    echo "CHANGELOG guard: generated ## v${NEW_VERSION} section present in the merged tree." >&2
  else
    echo "Warning: changelog-merge.js not found at '$CHANGELOG_MERGE_SCRIPT'; skipping the post-merge CHANGELOG section guard." >&2
  fi
fi

# ── Regenerate derived version files (only on actual release) ───────
# After the dev merge (final tree) and before tagging, run the repo's build
# so auto-generated derived version files (e.g. ContextHub src/version.ts)
# match the bumped package.json; then commit the regenerated tracked files
# (SA-0MV7WAUHZ009UWY2). This step is non-fatal for *regeneration*: a failed
# build logs a warning and the release continues, mirroring the CHANGELOG
# step. A build *failure* is caught by the fatal build gate below — this
# step's non-fatal semantics only govern committing regenerated files.
if [[ "$DRY_RUN" != "true" && -n "${NEW_VERSION:-}" ]]; then
  REGEN_SCRIPT="${SCRIPT_DIR}/regenerate-version.js"
  if [[ -f "$REGEN_SCRIPT" ]]; then
    # Capture the regeneration report so the release log names any submodule
    # pointer / pin file the build rewrote and the step restored to the
    # recorded commit (SA-0MW6LOXBO0008706). Non-fatal for regeneration: a
    # failed build logs a warning and this step continues, mirroring the
    # CHANGELOG step; the fatal build gate below blocks the release.
    REGEN_OUTPUT=""
    if ! REGEN_OUTPUT="$(node "$REGEN_SCRIPT" "$NEW_VERSION" 2>&1)"; then
      echo "Warning: derived version file regeneration failed (continuing with release)" >&2
    fi
    if [[ -n "$REGEN_OUTPUT" ]]; then
      echo "Regeneration: ${REGEN_OUTPUT}" >&2
    fi
  fi
elif [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: derived version files would be regenerated for v${NEW_VERSION:-<version>}"
fi

# ── Build / type-check gate on the merged dev→main tree (SA-0MWKQ5TXL005CLX5) ──
# The full-suite gate below asserts tests, but every test runner in the
# framework (vitest, node --test, pytest) transpiles or interprets without
# type-checking, so a tree that does not compile can still yield a green
# suite. This gate runs the repository's build (`package.json` scripts.build)
# on the merged tree and BLOCKS the release on failure — the real incident
# (ContextHub v1.0.30) shipped a merge that dropped code while leaving its
# consumers in place (9 TS2305/TS2724 errors) because the build step was
# non-fatal and tests do not type-check.
#
# Independent of the derived-version-file regeneration above: regeneration
# keeps its own non-fatal semantics for *its* purpose (committing regenerated
# files), while a build *failure* is always fatal here. It runs after the
# tree-modifying steps and before the tag, alongside the full-suite gate, so
# the asserted tree is exactly the tree that lands on main. Repos without a
# `scripts.build` are unaffected (no-op). SHIP_BUILD_SKIP=1 bypasses (logged;
# not recommended).
if [[ "$DRY_RUN" != "true" && "${SHIP_BUILD_SKIP:-}" != "1" ]]; then
  BUILD_GATE_SCRIPT="${SCRIPT_DIR}/assert-build.mjs"
  if [[ ! -f "$BUILD_GATE_SCRIPT" ]]; then
    echo "ERROR: build gate cannot run — assert-build.mjs not found at '$BUILD_GATE_SCRIPT'." >&2
    echo "  Refusing to release without a build assertion on the merged tree." >&2
    echo "  Set SHIP_BUILD_SKIP=1 to bypass (not recommended)." >&2
    exit 1
  fi
  echo "Release gate: running the repository build on the merged dev→main tree..." >&2
  if node "$BUILD_GATE_SCRIPT"; then
    echo "Release gate: build green on the merged tree." >&2
  else
    echo "ERROR: Build failed on the merged dev→main tree — the release is blocked." >&2
    echo "  The full-suite gate does not type-check; fix the build on dev and re-run the release." >&2
    echo "  SHIP_BUILD_SKIP=1 bypasses (not recommended)." >&2
    exit 1
  fi
elif [[ "$DRY_RUN" != "true" && "${SHIP_BUILD_SKIP:-}" == "1" ]]; then
  echo "WARNING: SHIP_BUILD_SKIP=1 — the build gate is BYPASSED; a tree that does not build may be released (not recommended)." >&2
elif [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: build gate would run the repository build on the merged tree"
fi

# ── Release full-suite backstop on the merged dev→main tree (SA-0MVECQUGF0064U81) ──
# The dev→main merge is the integration point: assert the merged tree is
# full green BEFORE the release is made (tag created, branch pushed, PR
# opened/merged). The release branch push is a feature-branch push, so the
# pre-push hook skips its test gate — this gate is the only full-suite
# assertion for the release. It runs AFTER the tree-modifying steps above
# (version bump, CHANGELOG, derived files) so the asserted tree is exactly
# the tree that lands on main.
#
# NAMED BACKSTOP (SA-0MXP8JSPC001AAXQ AC4): the per-command cache may serve a
# command whose input closure is unchanged, so this release gate deliberately
# runs the **true** full suite with `--no-cache` — every resolved command
# executes afresh, nothing is served or stored. It runs per release (the
# release cadence is at least daily) and is the fail-closed backstop proving
# the unchanged full test set still passes on the shipping dev tip.
# SHIP_TEST_SKIP=1 bypasses (not recommended).
#
# Hang-abort resume (SA-0MWEURY420040OMD): the cached runner keys on
# command + git state with a 2-hour TTL. A unit-stage hang/abort (exit 124, a
# signal kill, or a non-zero exit with no parsable test result) never
# destroys a green entry for the same tree: the green verdict is preserved and
# the abort recorded alongside it. So re-running this gate against the
# unchanged merged tree resumes green (``green_preserved_after_abort`` names
# the earlier abort rather than accepting it silently) instead of re-running
# every stage. A red verdict, a changed tree, or an expired TTL still executes
# and stores freshly — a real failure is never masked.
if [[ "$DRY_RUN" != "true" && "${SHIP_TEST_SKIP:-}" != "1" ]]; then
  TEST_RUNNER=""
  if [[ -f "$REPO_ROOT/skill/test/scripts/run_tests.py" ]]; then
    TEST_RUNNER="$REPO_ROOT/skill/test/scripts/run_tests.py"
  elif [[ -f "$HOME/.pi/agent/skills/test/scripts/run_tests.py" ]]; then
    TEST_RUNNER="$HOME/.pi/agent/skills/test/scripts/run_tests.py"
  fi
  if [[ -z "$TEST_RUNNER" ]]; then
    echo "ERROR: full-suite gate cannot run — run_tests.py not found." >&2
    echo "  Refusing to release without a full-suite assertion on the merged tree." >&2
    echo "  Set SHIP_TEST_SKIP=1 to bypass (not recommended)." >&2
    exit 1
  fi
  echo "Release gate: running the true full suite (release backstop) on the merged dev→main tree (--scope full --no-cache --strict-git-env)..." >&2
  if python3 "$TEST_RUNNER" --scope full --strict-git-env --no-cache 2>&1; then
    echo "Release gate: full suite green on the merged tree." >&2
  else
    echo "ERROR: Full test suite failed on the merged dev→main tree — the release is blocked." >&2
    echo "  Fix the failures on dev and re-run the release. SHIP_TEST_SKIP=1 bypasses (not recommended)." >&2
    exit 1
  fi
elif [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: full-suite gate would run on the merged tree (release backstop, --scope full --no-cache --strict-git-env)"
fi

# ── Create git tag (only on actual release) ───────────────────────
if [[ "$DRY_RUN" != "true" && -n "${NEW_VERSION:-}" ]]; then
  git tag -a "v${NEW_VERSION}" -m "Release v${NEW_VERSION}"
  echo "Created annotated tag v${NEW_VERSION} on merge commit"
elif [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run: tag v<version> would be created on the merge commit"
fi

if [[ "$DRY_RUN" == "true" ]]; then
  echo "Dry-run complete: no branch, merge commit, tag, push or PR was created; the live checkout and branches are untouched."
  exit 0
fi

# Push the release branch and tag
git push origin HEAD
if [[ -n "${NEW_VERSION:-}" ]]; then
  git push origin "v${NEW_VERSION}"
fi

# Create a PR
PR_TITLE="Merge dev → main (automated)"
PR_BODY="Automated release created by ship skill.\n\nIncludes CHANGELOG.md with work-item summaries from this release."
PR_URL=""

# Create PR and capture output
PR_OUT=$(gh pr create --title "$PR_TITLE" --body "$PR_BODY" --base main --head "$BRANCH" 2>&1) || {
  echo "Failed to create PR: $PR_OUT" >&2
  exit 1
}

# Extract PR URL from gh output
PR_URL=$(printf '%s' "$PR_OUT" | grep -Eo 'https?://[^[:space:]]+/pull/[0-9]+' | head -n1)
if [[ -z "$PR_URL" ]]; then
  PR_URL=$(printf '%s' "$PR_OUT" | grep -Eo 'https?://[^[:space:]]+' | head -n1)
fi

if [[ -z "$PR_URL" ]]; then
  echo "Failed to obtain PR URL (gh output below):" >&2
  printf '%s
' "$PR_OUT" >&2
  exit 1
fi

echo "PR created: $PR_URL"

# Optionally wait for status checks or merge immediately
# Attempt to merge (this will obey GitHub protections and fail if checks are required)
if [[ "$FORCE" == "true" ]]; then
  echo "Force flag provided: attempting to merge PR immediately"
  gh pr merge "$PR_URL" --merge --delete-branch || {
    echo "Failed to merge PR" >&2
    exit 1
  }
  echo "PR merged: $PR_URL"
  # ── Post-merge verification (defense in depth, SA-0MSJ2XMQL006CVQS) ──
  # Confirm the merge actually landed on origin/main before signalling
  # success. Without this, a silently-skipped/failed merge could still let
  # the run-release.js close step run and spuriously close work items with
  # a "Shipped in v<version>" reason even though the release never landed.
  git fetch origin main:refs/remotes/origin/main || {
    echo "Failed to fetch origin/main after PR merge" >&2
    exit 1
  }
  if git merge-base --is-ancestor "$BRANCH" origin/main 2>/dev/null; then
    echo "Merge verified: release branch $BRANCH is an ancestor of origin/main"
  else
    echo "ERROR: release branch $BRANCH is NOT on origin/main after merge — the release did not land." >&2
    exit 1
  fi
else
  echo "Release prepared. The PR $PR_URL should be merged once status checks pass (if any are configured) and reviewers approve."
fi

# Audit logging could be added here (e.g., call wl comment add ...)

exit 0
