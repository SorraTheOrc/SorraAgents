# Standup skill — implementation reference

Deep operational detail relocated from `skill/standup/SKILL.md` (reduction
tracked by SA-0MWY54ITT00409WU). The SKILL.md is the agent-facing rendering
brief; this document preserves the full CLI, sync/commit and podcast
behaviour for maintainers. Workflow semantics are unchanged.

## Full CLI

```bash
python3 $(skill_path standup)/scripts/generate_standup.py [--json] [--count N] [--verbose] [--output-path <path>] [--startTime <ISO>] [--duration <hours>] [--worklog-dir <path>] [--no-sync] [--no-commit] [--commit-report <path>]
```

| Flag | Default | Description |
|---|---|---|
| `--json` | off | Raw JSON output instead of markdown. Streamed to **stdout** unless `--output-path` is given (then written to that file) |
| `--count / -n N` | 20 (herdr config) | Herdr browse window |
| `--verbose` | off | Extra detail (priority, status, stage) |
| `--output-path <path>` | `./standups/YYYY_MM_DD.md` (markdown only) | Write the rendered report to file; defaults to today's dated file in `./standups/` relative to the project root (the worklog parent when `--worklog-dir` / `WL_WORKLOG_DIR` is set, otherwise `cwd`), created if missing. `--output-path` overrides the default; default uses `YYYY_MM_DD` from the report generation date (local datetime, zero-padded). With `--json`, `--output-path` writes the raw JSON to the given path instead of stdout |
| `--startTime <ISO>` | prev day 06:00 | Window start (e.g. `2026-09-03T06:00:00`) |
| `--duration <hours>` | 24 | Window length in hours |
| `--worklog-dir <path>` | cwd | Explicit `.worklog` dir (e.g. `/path/to/project/.worklog`); also honored via `WL_WORKLOG_DIR` env var. Bypasses cwd-based resolution so the report works from any directory |
| `--no-sync` | off | Skip the initial `wl sync` (offline/deterministic runs and tests) |
| `--no-commit` | off | Skip the git commit + push of the report file just written (offline/deterministic runs and tests). By default the file is committed and the current branch pushed, non-fatally |
| `--commit-report <path>` | off | Persist an already-written report file (the agent-clustered rendering path) with the shared commit helper and exit 0; never hand-roll `git add` / `git commit` |

Default time window: **24 hours starting at 06:00 the previous day** (yesterday 06:00 → today 06:00). Override with `--startTime` and/or `--duration`.

The opt-in `STANDUP_PODCAST` env flag is not a CLI flag; it is documented in
[Podcast publication](#podcast-publication-post-step).

## Sync-first

Before its first `wl next` / `wl list` fetch, the script runs `wl sync` (via the
shared `worklog_sync` helper) so the Herdr selection list and completions
reflect the shared remote state.

- **Lock-aware**: passes `--if-idle`, so a concurrent sync makes this one skip
  (exit 0) rather than block or pile up.
- **Non-fatal**: offline, unborn-HEAD, author-gate, lock-contention, or a
  missing `.worklog` context is logged as a warning; the report is still
  generated from local data and the exit code is unchanged.
- **Disable** with `--no-sync` for offline or deterministic runs (tests use
  this to stay hermetic).

## Commit-and-push

When the report is written to a file (the default dated path under `standups/`
or an explicit `--output-path`), the script commits **only that file** and
pushes the current branch so standup history is versioned automatically.

- **Surgical**: `git add -- <file>` → `git commit -m "…" -- <file>` →
  `git push`, anchored to the resolved project root (the worklog parent when
  `--worklog-dir` / `WL_WORKLOG_DIR` is set, otherwise cwd). An unrelated
  staged change is never swept into the commit.
- **Atomic and guard-safe** (SA-0MXNY876T002HFKY): the refusal predicate is
  `shared.main_checkout_guard.main_checkout_dev_commit_refusal`. When the
  main-checkout guard refuses a commit on `dev` in the main checkout (the
  `.githooks/pre-commit` refusal, operator override unset), the helper copies
  the report into a temporary linked worktree detached at the current `dev`
  tip, commits only that file there, pushes `HEAD:dev`, and removes the
  worktree — the main checkout never keeps a staged or untracked report (its
  local copy is restored/removed). The override
  (`ALLOW_MAIN_CHECKOUT_DEV_COMMIT`) is never set from the helper.
- **Rollback**: every failure path (stage/commit error, worktree add/copy/
  commit/push error) unstages the report entry, removes a report file this run
  created (or a pre-staged orphan), restores a tracked report to `HEAD`, and
  emits a warning naming the recovery command
  (`git reset -q -- <path> && rm -f -- <path>`).
- **`main` push guard**: on `main`/`master` the report is committed locally but
  **not** pushed (warning); the repo policy is "push only to `dev`".
- **Non-fatal**: a non-git directory, unborn/empty repo, unset author identity,
  missing upstream, or an offline/rejected push is logged as a warning; the
  report is still written and the exit code is unchanged.
- **Idempotent**: re-running with an unchanged report is a no-op ("nothing to
  commit").
- **Lock-free and bounded**: no locks; every git call uses `COMMIT_TIMEOUT`.
- **`--json` to stdout writes no file**, so it performs no commit/push.
- **Disable** with `--no-commit` for offline/deterministic runs.
- **Agent-clustered path**: `--commit-report <path>` calls the same helper on an
  already-written clustered report (`created_by_run=True`) and exits 0, so the
  skill never hand-rolls `git add` / `git commit`.

> The machine-local `standups/` entry in `.git/info/exclude` was a stopgap and
> has been removed — an ignored path would make `git add` silently skip the
> file and the commit a silent no-op.

For residue left by a run interrupted before (or outside) the helper, see
[Recovering a leftover standup report](#recovering-a-leftover-standup-report).

### Recovering a leftover standup report

A standup run interrupted before its commit can leave `standups/YYYY_MM_DD.md`
staged (`A `) or untracked in the main checkout. The next
`implement.py finish` then reports `placement_violation` — the placement guard
treats the residue as foreign uncommitted work — even though the file is
automation output, not the driven child's work. The atomic, guard-safe helper
described above makes new residue unlikely; this procedure is for runs
interrupted before the helper's rollback, or predating it.

Recover with **one** of the following, then confirm the main checkout is clean
(`git status --porcelain` empty):

1. **Commit it (operator override).** The report is legitimate standup history;
   commit it through the documented operator override and push per repo policy:

   ```bash
   ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1 git commit -m "chore(standup): add standup report YYYY_MM_DD" -- standups/YYYY_MM_DD.md
   git push origin HEAD:refs/heads/dev
   ```

   `ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1` is the operator override for the
   `.githooks/pre-commit` refusal of direct `dev` commits in the main checkout
   (SA-0MWM8XZNI0028SRU); the standup helper never sets it itself.

2. **Unstage and remove, then re-run the standup.** Discard the residue and
   regenerate it — the same recovery command the helper's rollback warnings
   emit:

   ```bash
   git reset -q -- standups/YYYY_MM_DD.md && rm -f -- standups/YYYY_MM_DD.md
   ```

   Then re-run `/skill:standup` (or `generate_standup.py`); the fresh run
   writes and commits the report atomically via the helper above.

Once the main checkout is clean, any `implement.py finish` blocked solely by
the standup residue can be re-run. Worked example: `standups/2026_12_14.md`
was recovered by option 1 as commit `406710681` (parent work item
SA-0MXNWP2TW007PONB).

## Podcast publication (post-step)

When the script writes and commits a report, it can also publish that day's
podcast episode by invoking ContentCreator's per-project standup→podcast
pipeline. The post-step is **opt-in and off by default**.

Enable it with the `STANDUP_PODCAST` environment flag:

```bash
STANDUP_PODCAST=1 python3 $(skill_path standup)/scripts/generate_standup.py
```

| Setting | Default | Description |
|---|---|---|
| `STANDUP_PODCAST` | unset (off) | `1` enables the post-step; any other value (including `0`) leaves it dormant |
| `STANDUP_PODCAST_SCRIPT` | `scripts/standup-podcast.sh` in a sibling `ContentCreator` checkout | Override the path to ContentCreator's entry point |

**When it fires.** Only after a report file has been written *and* committed.
It never fires for `--no-sync`, `--no-commit`, or `--json`-to-stdout runs, which
are the offline/deterministic and fetch-data paths.

**What it invokes.** ContentCreator's entry point with the CLI-flags contract:

```bash
# resolved from the ContentCreator checkout, not this skill's directory
cd "${CONTENT_CREATOR_ROOT:-$HOME/projects/ContentCreator}"
bash scripts/standup-podcast.sh \
    --project <slug> --project-name <Project> \
    --report <project_root>/standups/YYYY_MM_DD.md
```

The project slug is auto-detected from `resolve_project_name()` (the same
helper as the report heading, honouring `--worklog-dir` / `WL_WORKLOG_DIR`) and
slugified; `ContextHub` → `contexthub` → the series
`contexthub-standups` at `/podcast/contexthub-standups/feed.xml`.

**Outcome.** The entry point prints `standup-podcast-result: <outcome>` and
uses stable exit codes (0 = produced / already up to date / no report;
non-zero = failure). The post-step maps them to `published` / `up-to-date` /
`failed`.

**Never fatal.** Every failure mode is a warning to stderr and never changes
the standup's exit code or the report just written:

- a missing ContentCreator checkout (or a missing entry point) is a graceful
  skip — the hook looks for `scripts/standup-podcast.sh` in a sibling
  `ContentCreator` checkout (next to the project root);
- a non-zero exit (usage error, review failure, TTS failure) is a warning;
- an already-produced date reports `up-to-date` and is an idempotent no-op, so
  re-running never duplicates an episode.

The ContentCreator contract (entry point plus parameterised CLI) is built
contract-first and degrades to a warning if that contract is unavailable.

## Data sources and selection internals

The `--json` payload is the whole data contract for rendering: one item array
per section (`yesterday_items`, `today_critical_items`,
`today_additional_items`, `regressions_items`), `blockers_tts` for blockers,
and the pre-formatted `*_tts` line arrays for each section. `project_name` and
`window` supply the header and the report window; `herdr`/`queue` and the
`format_item` fields remain for back-compat consumers.

Script internals mirror `fetcher.ts` exactly: `wl next -n N --include-in-progress`
+ the two mandatory `wl list` subsets → merged unique by id → `selectWorkItems`
(root-only, `stage != done`, mandatory-always) → `regroupWorkItems`.

- **Yesterday** (`wl list --status completed --stage in_review`) is *not* limited to the Herdr list — it fetches all completions in the window.
- **Regressions** compares the latest full `.worklog/worklog-data.jsonl` snapshot before the window start against current items to flag `completed/in_review` → `open/in_review` slips during the window.

The project name in the header is resolved by the shared
`skill.shared.project_name.resolve_project_name()` helper: it reads
`projectName` from `<worklog_dir>/config.yaml` (honouring
`--worklog-dir` / `WL_WORKLOG_DIR`), falls back to the `.worklog` parent
directory name, then the current working directory name. The JSON output of
generate_report() also carries a `project_name` field for downstream consumers.

Today's focus list includes **all** open critical items (regardless of count) plus additional non-critical items to reach **5 total** where possible. If 5 or more critical items are open, no additional items are shown.
