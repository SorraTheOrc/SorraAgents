#!/usr/bin/env bash
set -euo pipefail

DEFAULT_SRC="$HOME/projects/SorraAgents"
PROMPTS_LINK="$HOME/.pi/agent/prompts"
SKILLS_LINK="$HOME/.pi/agent/skills"
AGENTS_LINK="$HOME/.pi/agent/AGENTS.md"

# expand leading ~ if present
expand_path() {
  local p="$1"
  if [[ "$p" == ~* ]]; then
    printf "%s" "${p/#\~/$HOME}"
  else
    printf "%s" "$p"
  fi
}

create_symlink() {
  local link="$1" target="$2"
  mkdir -p "$(dirname "$link")"

  # get canonical target if possible
  if command -v readlink >/dev/null 2>&1; then
    target_canon=$(readlink -f "$target" 2>/dev/null || true)
  else
    target_canon="$target"
  fi

  if [ -L "$link" ]; then
    # existing symlink
    existing=$(readlink -f "$link" 2>/dev/null || true)
    if [ -n "$existing" ] && [ "$existing" = "$target_canon" ]; then
      echo "OK: symlink already correct: $link -> $existing"
      return 0
    fi
  fi

  # If a non-symlink file/dir exists, back it up
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    backup="${link}.bak.$(date +%s)"
    echo "Backing up existing $link -> $backup"
    mv "$link" "$backup"
  fi

  ln -sfn "$target" "$link"
  echo "Created symlink: $link -> $target"
}

# Determine source directory
if [ -d "$DEFAULT_SRC" ]; then
  SRC_DIR="$DEFAULT_SRC"
  echo "Using source directory: $SRC_DIR"
else
  echo "Default source directory not found: $DEFAULT_SRC"
  while true; do
    read -r -e -p "Enter the SorraAgents project folder to link from (or 'q' to quit): " user_input
    if [ "$user_input" = "q" ] || [ "$user_input" = "Q" ]; then
      echo "Aborted by user." >&2
      exit 1
    fi
    user_input=$(expand_path "$user_input")
    if [ -d "$user_input" ]; then
      SRC_DIR="$user_input"
      break
    fi
    echo "Directory not found: $user_input"
  done
fi

PROMPTS_SRC="$SRC_DIR/command"
SKILLS_SRC="$SRC_DIR/skill"
AGENTS_SRC="$SRC_DIR/AGENTS_GLOBAL.md"

# Validate source subdirs exist. If missing, prompt for a different root dir until both are found.
while true; do
  missing_prompts=0
  missing_skills=0

  if [ ! -d "$PROMPTS_SRC" ]; then
    echo "Missing: prompts source directory not found: $PROMPTS_SRC" >&2
    missing_prompts=1
  fi
  if [ ! -d "$SKILLS_SRC" ]; then
    echo "Missing: skills source directory not found: $SKILLS_SRC" >&2
    missing_skills=1
  fi

  if [ $missing_prompts -eq 0 ] && [ $missing_skills -eq 0 ]; then
    break
  fi

  echo ""
  read -r -e -p "Enter the SorraAgents project folder that contains 'command' and 'skill' (or 'q' to quit): " user_root
  if [ -z "$user_root" ]; then
    echo "No directory entered. Aborted."; exit 1
  fi
  if [ "$user_root" = "q" ] || [ "$user_root" = "Q" ]; then
    echo "Aborted by user." >&2
    exit 1
  fi
  user_root=$(expand_path "$user_root")
  if [ ! -d "$user_root" ]; then
    echo "Directory not found: $user_root" >&2
    continue
  fi

  SRC_DIR="$user_root"
  PROMPTS_SRC="$SRC_DIR/command"
  SKILLS_SRC="$SRC_DIR/skill"
  echo "Using source directory: $SRC_DIR"

  # loop back and re-check
done

create_symlink "$PROMPTS_LINK" "$PROMPTS_SRC"
create_symlink "$SKILLS_LINK" "$SKILLS_SRC"
create_symlink "$AGENTS_LINK" "$AGENTS_SRC"

# --- Required skill verification --------------------------------------------
# The whole skill/ tree is symlinked above, so every skill placed under skill/
# is exposed automatically on a fresh install. Verify the canonical skill set
# (including the test-churn analyser, SA-0MV28WS5G004YNNS) is present so a
# partial or broken checkout is surfaced at install time. Fail-open: a missing
# skill warns rather than aborting the install.
REQUIRED_SKILLS=(audit implement test test-churn)
for required_skill in "${REQUIRED_SKILLS[@]}"; do
  if [ -f "$SKILLS_SRC/$required_skill/SKILL.md" ]; then
    echo "OK: skill exposed: $required_skill"
  else
    echo "WARNING: expected skill missing: $SKILLS_SRC/$required_skill/SKILL.md" >&2
  fi
done

# --- Pi extension symlinks --------------------------------------------------
# Wire this repository's `pi-client/*` extensions into the global extension
# discovery directory so they load in every pi session. Extensions are
# directories containing an `index.ts`/`index.js` entry point (jiti-loaded, no
# build step) — see pi-client/voice-input and pi-client/proxy-sse-signals.
EXTENSIONS_LINK="$HOME/.pi/agent/extensions"
PI_CLIENT_SRC="$SRC_DIR/pi-client"
if [ -d "$PI_CLIENT_SRC" ]; then
  for ext_path in "$PI_CLIENT_SRC"/*/; do
    [ -d "$ext_path" ] || continue
    ext_name="$(basename "$ext_path")"
    if [ -f "$ext_path/index.ts" ] || [ -f "$ext_path/index.js" ]; then
      create_symlink "$EXTENSIONS_LINK/$ext_name" "${ext_path%/}"
    fi
  done
fi

# --- Pi global config installation / export --------------------------------
# Repo-side pi config directory (relative to repo root)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_PI_CONFIG="$REPO_ROOT/.pi-config/agent"
DEST_PI="$HOME/.pi/agent"

# Merge the tracked pi config into the destination directory.
#
# The merge helper (scripts/merge_pi_agent_config.py) is idempotent and
# non-destructive: it adds/refreshes tracked providers and unions
# enabledModels while preserving local-only providers, models, overrides and
# settings; it writes a single timestamped <file>.bak.<ts> backup before the
# first change, writes atomically, installs the tracked file whole when the
# destination is missing, and never prompts (safe under stdin=/dev/null).
# A non-zero exit (e.g. unparseable destination JSON, which the helper leaves
# untouched) is warned about but does not abort the install.
merge_agent_config() {
  local tracked_dir="$1" dest_dir="$2"
  local merge_out merge_rc=0
  merge_out=$(python3 "$SCRIPT_DIR/merge_pi_agent_config.py" "$tracked_dir" "$dest_dir" 2>&1) || merge_rc=$?
  printf '%s\n' "$merge_out"
  if [ "$merge_rc" -ne 0 ]; then
    echo "WARNING: pi config merge reported a problem (exit $merge_rc); existing files were left intact." >&2
  fi
}

# If the repo contains a .pi-config/agent, apply it to the global config
if [ -d "$REPO_PI_CONFIG" ]; then
  echo "Installing global pi config from repository: $REPO_PI_CONFIG -> $DEST_PI"
  mkdir -p "$DEST_PI"
  merge_agent_config "$REPO_PI_CONFIG" "$DEST_PI"
  # If an example auth exists in the repo, do NOT copy auth files. Instead instruct the user to login with pi
  if [ -e "$REPO_PI_CONFIG/auth.json.example" ] && [ ! -e "$DEST_PI/auth.json" ]; then
    echo "Authentication not configured. After installation run:"
    echo "  pi login"
    echo "This will open a browser and create ~/.pi/agent/auth.json for you. Do NOT store real credentials in the repository."
  fi

else
  # No repo config - if user has a local config, offer to export it into the repo for tracking
  if [ -d "$DEST_PI" ]; then
    found=0
    for f in settings.json models.json; do
      [ -e "$DEST_PI/$f" ] && found=1 || true
    done
    if [ $found -eq 1 ]; then
      read -r -e -p "Found existing ~/.pi/agent config. Would you like to copy non-secret config files into $REPO_ROOT/.pi-config/agent for tracking in git? [y/N]: " resp || true
      case "$resp" in
        [yY]|[yY][eE][sS])
          mkdir -p "$REPO_PI_CONFIG"
          for f in settings.json models.json; do
            if [ -e "$DEST_PI/$f" ]; then
              cp -a "$DEST_PI/$f" "$REPO_PI_CONFIG/$f" && echo "Exported $f -> $REPO_PI_CONFIG/$f"
            fi
          done
          # Do NOT export auth.json or create an auth.json.example. Instead instruct the user to run `pi login` locally to create auth credentials
          if [ -e "$DEST_PI/auth.json" ]; then
            echo "Found local auth.json. For security we will NOT export it into the repository."
            echo "Users should run:"
            echo "  pi login"
            echo "after installing the tracked config to create their own ~/.pi/agent/auth.json."
          fi
          ;;
        *) echo "Skipping export of local config." ;;
      esac
    fi
  fi
fi

# If auth.json is still missing, remind the user to login with pi to create credentials
if [ ! -e "$DEST_PI/auth.json" ]; then
  echo ""
  echo "To finish setup and authenticate, run the following command now:"
  echo "  pi login"
  echo "This will open a browser and create ~/.pi/agent/auth.json for your account."
fi

# ── skill_path shim installation ──────────────────────────────────────────
# The install_pi.sh script must install the skill_path shim (source: this
# repo's scripts/skill_path) into $HOME/.pi/agent/bin/skill_path so that
# $(skill_path <name>) works in bash from any project CWD.  This block is
# fail-open: if $HOME/.pi/agent/bin is not on PATH the shim is still created
# but a warning is emitted.

SHIM_SRC="$SRC_DIR/scripts/skill_path"
SHIM_DST="$HOME/.pi/agent/bin/skill_path"

if [ -f "$SHIM_SRC" ]; then
  mkdir -p "$(dirname "$SHIM_DST")"

  if [ -f "$SHIM_DST" ] && [ -x "$SHIM_DST" ]; then
    echo "OK: skill_path shim already installed: $SHIM_DST"
  else
    cp "$SHIM_SRC" "$SHIM_DST"
    chmod +x "$SHIM_DST"
    echo "Installed skill_path shim: $SHIM_DST"
  fi
else
  echo "WARNING: source skill_path shim not found at $SHIM_SRC; skipping shim install" >&2
fi

# Warn (non-fatal) if ~/.pi/agent/bin is not on PATH.  The shim must be
# invocable as a bare command — $(skill_path report) — so it needs to be
# first on PATH (as documented).
pif_bin="$HOME/.pi/agent/bin"
if ! echo "$PATH" | tr ':' '\n' | grep -qx "$pif_bin"; then
  echo "WARNING: $pif_bin is not on PATH. The skill_path shim must be" >&2
  echo "invocable as a bare command (e.g. \$(skill_path report))." >&2
  echo "Add this to your shell profile:" >&2
  echo "  export PATH=\"$pif_bin:\$PATH\"" >&2
fi
# ── Central Worklog post-pull hook installation ──────────────────────────
# The committed project hooks (.githooks/post-checkout, post-merge,
# post-rewrite, all worklog:post-pull-hook:v1) delegate to the shared
# .githooks/worklog-post-pull. They install nothing, so a fresh environment
# used to fail every checkout/merge with `exec: .../worklog-post-pull: not
# found` and the post-pull `wl sync` never ran (SA-0MU8CRX1X008IORP). Install
# the central script here as an executable symlink to this repo's committed
# source, so hook fixes propagate without a reinstall. The project's own
# committed hooks are left untouched.
#
# Portability (SA-0MVK1Q30O0067NXX): the committed wrappers resolve the script
# portably - the repository's own .githooks/worklog-post-pull first, this
# central path ($HOME/.config/pi/.githooks/worklog-post-pull) second, then a
# single stderr notice and exit 0 - so they work on any machine or username.
#
# Set PI_SKIP_HOOK_INSTALL=1 to skip (the same opt-out as the pre-push wiring).
# The install is machine-wide, so it does not require being inside a git repo.
if [ "${PI_SKIP_HOOK_INSTALL:-0}" != "1" ]; then
  POST_PULL_SRC="$SRC_DIR/.githooks/worklog-post-pull"
  POST_PULL_DST="$HOME/.config/pi/.githooks/worklog-post-pull"

  if [ -f "$POST_PULL_SRC" ]; then
    chmod +x "$POST_PULL_SRC" 2>/dev/null || true
    # create_symlink is idempotent: it creates the parent directory, reports an
    # already-correct symlink, and backs up (never deletes) a foreign file.
    create_symlink "$POST_PULL_DST" "$POST_PULL_SRC"
    chmod +x "$POST_PULL_DST" 2>/dev/null || true
    echo "OK: central post-pull hook installed: $POST_PULL_DST"
  else
    echo "WARNING: source post-pull hook not found at $POST_PULL_SRC; skipping central hook install" >&2
  fi

  # Fail-open portability check (SA-0MVK1Q30O0067NXX): warn only about
  # *legacy* (or forked) wrappers that still `exec` a literal absolute path.
  # Those break on any machine whose path differs, and the install above cannot
  # fix them; the portable wrappers resolve the script repo-relatively and
  # never hard-code a per-user path, so they stay silent here.
  POST_PULL_REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  if [ -n "$POST_PULL_REPO_ROOT" ]; then
    for post_pull_wrapper in post-checkout post-merge post-rewrite; do
      post_pull_wrapper_file="$POST_PULL_REPO_ROOT/.githooks/$post_pull_wrapper"
      [ -f "$post_pull_wrapper_file" ] || continue
      # Legacy = execs a literal absolute path, or names a per-user home
      # directory (/home/<user>, /Users/<user>, /root) anywhere.
      if grep -Eq '^[[:space:]]*exec[[:space:]]+"?/|/(home|Users|root)/' "$post_pull_wrapper_file" 2>/dev/null; then
        echo "WARNING: $post_pull_wrapper_file execs a hard-coded absolute path;" >&2
        echo "  git checkout/merge and 'git worktree add' fail with 'not found' on any" >&2
        echo "  machine where that path is absent. Install the portable wrapper:" >&2
        echo "    cp $SRC_DIR/.githooks/$post_pull_wrapper $post_pull_wrapper_file" >&2
        echo "  (it resolves .githooks/worklog-post-pull, then $POST_PULL_DST)" >&2
      fi
    done
  fi
fi

# ── Context-budget pre-push hook wiring ───────────────────────────────────
# Install a pre-push hook (worklog sync + context-budget gate + branch policy)
# into the *current project* and configure git to use .githooks/. The gate's
# measure_context.py resolves via the installed global skill symlink
# (~/.pi/agent/skills/context-audit/scripts/measure_context.py); each project
# ships its own per-project thresholds file
# (docs/dev/context-budget.thresholds.json) generated via
# `measure_context.py --generate-thresholds`.
#
# Two hook variants exist. The canonical source repo (SorraAgents) ships a
# repo-local full-suite runner, so it gets the v4 hook (.githooks/pre-push:
# context-budget gate + worklog sync + branch policy + full-suite test gate).
# Every other project gets the framework v2 hook (.githooks/pre-push.v2:
# context-budget gate + worklog sync + branch policy, NO full-suite gate) —
# only SorraAgents ships skill/test/scripts/run_tests.py, and the v4
# full-suite gate would otherwise hard-fail every dev/main push in a project
# that lacks the repo-local runner (SA-0MV8M4OVX000QHSM).
#
# Set PI_SKIP_HOOK_INSTALL=1 to skip hook wiring entirely.
if [ "${PI_SKIP_HOOK_INSTALL:-0}" != "1" ]; then
  CURRENT_REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  if [ -n "$CURRENT_REPO_ROOT" ]; then
    GITHOOKS_DIR="$CURRENT_REPO_ROOT/.githooks"
    if [ -f "$CURRENT_REPO_ROOT/skill/test/scripts/run_tests.py" ]; then
      HOOK_SRC="$SRC_DIR/.githooks/pre-push"
      HOOK_LABEL="v4"
    else
      HOOK_SRC="$SRC_DIR/.githooks/pre-push.v2"
      HOOK_LABEL="framework v2"
    fi
    HOOK_DST="$GITHOOKS_DIR/pre-push"

    # 1. Ensure the selected hook is present in .githooks/pre-push and is the
    #    current version (idempotent). The hook carries a stable version marker
    #    (`# worklog:pre-push-hook:vN`); an installed copy whose marker differs
    #    from the source is refreshed in place, so a hook bump propagates to
    #    already-wired projects on the next install run without manual removal.
    if [ -f "$HOOK_SRC" ]; then
      HOOK_SRC_MARKER="$(grep -m1 '^# worklog:pre-push-hook:' "$HOOK_SRC" 2>/dev/null || true)"
      HOOK_DST_MARKER="$(grep -m1 '^# worklog:pre-push-hook:' "$HOOK_DST" 2>/dev/null || true)"
      if [ ! -f "$HOOK_DST" ]; then
        mkdir -p "$GITHOOKS_DIR"
        cp "$HOOK_SRC" "$HOOK_DST"
        chmod +x "$HOOK_DST"
        echo "Installed $HOOK_LABEL pre-push hook: $HOOK_DST (context-budget gate + worklog sync)"
      elif [ -n "$HOOK_SRC_MARKER" ] && [ "$HOOK_DST_MARKER" != "$HOOK_SRC_MARKER" ]; then
        cp "$HOOK_SRC" "$HOOK_DST"
        chmod +x "$HOOK_DST"
        echo "Refreshed $HOOK_LABEL pre-push hook: $HOOK_DST ($HOOK_DST_MARKER -> $HOOK_SRC_MARKER)"
      else
        echo "OK: pre-push hook already present: $HOOK_DST"
      fi
    else
      echo "WARNING: source $HOOK_LABEL pre-push hook not found at $HOOK_SRC; skipping hook install" >&2
    fi

    # 2. Configure git to use .githooks/ (idempotent).
    current_hooks_path="$(git config --get core.hooksPath 2>/dev/null || true)"
    if [ "$current_hooks_path" != ".githooks" ]; then
      git config core.hooksPath .githooks
      echo "Set core.hooksPath = .githooks in $(git rev-parse --show-toplevel)"
    else
      echo "OK: core.hooksPath already set to .githooks"
    fi

    # 3. Verify the global context-audit skill path is available for the gate.
    GLOBAL_MEASURE="$HOME/.pi/agent/skills/context-audit/scripts/measure_context.py"
    if [ -f "$GLOBAL_MEASURE" ]; then
      echo "OK: global context-audit measure_context.py found: $GLOBAL_MEASURE"
    else
      echo "WARNING: global context-audit measure_context.py not found at $GLOBAL_MEASURE" >&2
      echo "  The pre-push gate is fail-open (skips) until the skill is installed." >&2
    fi

    # 4. Inform about per-project thresholds.
    THRESHOLDS_FILE="$CURRENT_REPO_ROOT/docs/dev/context-budget.thresholds.json"
    if [ -f "$THRESHOLDS_FILE" ]; then
      echo "OK: context-budget thresholds found: $THRESHOLDS_FILE"
    else
      echo "NOTE: no per-project context-budget thresholds found. Generate one with:" >&2
      echo "  python3 $HOME/.pi/agent/skills/context-audit/scripts/measure_context.py --write-thresholds docs/dev/context-budget.thresholds.json" >&2
    fi

    # 5. Verify the checkout's git identity before the pre-push worklog sync
    #    (SA-0MUJ2VMF7000UHCX). A stale/foreign user.email makes `wl sync`'s
    #    author-identity gate refuse to merge Worklog data; surface it at
    #    install time so it is actionable. Non-fatal (fail-open).
    #
    #    The gate accepts commits authored by this checkout's `user.email` or
    #    by an entry in `.worklog/config.yaml` `syncAllowedAuthors`, and always
    #    refuses empty author emails. Set the canonical identity with
    #    `git config --local user.email <email>`; a deliberately different
    #    framework identity such as `pi@local` belongs in `syncAllowedAuthors`
    #    (exact email only). One-off incident remedy: `wl sync
    #    --allow-foreign-author`. Reference: docs/dev/worklog-sync.md
    #    ("Author-identity gate").
    IDENTITY_GUARD="$CURRENT_REPO_ROOT/scripts/check_git_identity.py"
    if [ -f "$IDENTITY_GUARD" ]; then
      if identity_output="$(python3 "$IDENTITY_GUARD" --repo-root "$CURRENT_REPO_ROOT" 2>&1)"; then
        echo "OK: git identity guard passed (wl sync author-identity gate satisfied)"
      else
        echo "WARNING: git identity guard failed — wl sync may refuse to merge Worklog data" >&2
        printf '%s\n' "$identity_output" >&2
      fi
    fi

    # 6. Install/refresh the main-checkout pre-commit guard
    #    (SA-0MWM8XZNI0028SRU). It refuses a commit on `dev` in the main
    #    checkout so an ad-hoc agent commit cannot poison the published-tip
    #    invariant that `implement.py start` depends on. Idempotent, with the
    #    same version-marker refresh contract as the pre-push hook above
    #    (`# worklog:pre-commit-hook:vN`): copied when missing or when the
    #    installed marker differs from the source. Installed into the *current
    #    project's* .githooks/ beside the pre-push hook, so a fresh project's
    #    initial commit is never blocked (the hook allows an unborn branch).
    PRECOMMIT_SRC="$SRC_DIR/.githooks/pre-commit"
    PRECOMMIT_DST="$GITHOOKS_DIR/pre-commit"
    if [ -f "$PRECOMMIT_SRC" ]; then
      PRECOMMIT_SRC_MARKER="$(grep -m1 '^# worklog:pre-commit-hook:' "$PRECOMMIT_SRC" 2>/dev/null || true)"
      PRECOMMIT_DST_MARKER="$(grep -m1 '^# worklog:pre-commit-hook:' "$PRECOMMIT_DST" 2>/dev/null || true)"
      if [ ! -f "$PRECOMMIT_DST" ]; then
        cp "$PRECOMMIT_SRC" "$PRECOMMIT_DST"
        chmod +x "$PRECOMMIT_DST"
        echo "Installed pre-commit main-checkout guard: $PRECOMMIT_DST"
      elif [ -n "$PRECOMMIT_SRC_MARKER" ] && [ "$PRECOMMIT_DST_MARKER" != "$PRECOMMIT_SRC_MARKER" ]; then
        cp "$PRECOMMIT_SRC" "$PRECOMMIT_DST"
        chmod +x "$PRECOMMIT_DST"
        echo "Refreshed pre-commit main-checkout guard: $PRECOMMIT_DST ($PRECOMMIT_DST_MARKER -> $PRECOMMIT_SRC_MARKER)"
      else
        echo "OK: pre-commit main-checkout guard already present: $PRECOMMIT_DST"
      fi
    else
      echo "WARNING: source pre-commit hook not found at $PRECOMMIT_SRC; skipping pre-commit guard install" >&2
    fi
  else
    echo "WARNING: not inside a git repo; skipping pre-push hook wiring" >&2
  fi
fi

echo "Done."
