# Workflow & Skills Repository

SorraAgents provides agent skills and workflows for software development,
orchestrated by [ContextHub](https://github.com/TheWizardsCode/ContextHub) (a sister project). The skills can be used with other orchestration systems —
including humans — but they are optimised for ContextHub.

## Purpose

- Provide agent skills and workflows for software development: planning, implementation, testing, auditing, and release.
- Support orchestration by ContextHub (a sister project), while remaining usable with other orchestration systems.
- Provide templates and checklists to guide feature implementation, testing, and release.

## Terminology Policy

"Acceptance Criteria" is the canonical term for work-item requirements. "Success Criteria" is an accepted synonym and may be used interchangeably. When defining work items, prefer the heading **Acceptance Criteria** (synonym: Success Criteria) for consistency.

Criteria are read **table-first** from the worklog `acceptance_criteria` table (`wl ac show <id> --json`); a store that has not run `wl doctor upgrade` keeps working through the documented prose fallback, reading the `## Acceptance Criteria` section via the shared reader `skill/shared/tree_coverage.py::fetch_acceptance_criteria` (`source="table"` vs `source="prose"`). Per-criterion **status is advisory** (no skill gates closure on AC status), and the table is delivered by the ContextHub dependency `WL-0MWXBHODR002ZLJG`. See [docs/dev/plan-skill-reference.md](docs/dev/plan-skill-reference.md#acceptance-criteria-source-the-ac-table) and [docs/dev/audit-skill-reference.md](docs/dev/audit-skill-reference.md#acceptance-criteria-source-the-ac-table-sa-0mwy747sx001ybr6).

## Repository structure

- agent/: workflow and agent-focused reference guides (e.g., [agent/forge.md](agent/forge.md), [agent/ship.md](agent/ship.md)).
- command/: design, intake, implementation and review process documents (see [command/implement.md](command/implement.md)).
- skill/: skill templates and utilities to scaffold and package agent skills (see [skill/skill-creator/SKILL.md](skill/skill-creator/SKILL.md)).
  - [skill/skills-script-paths.md](skill/skills-script-paths.md): Best practices for referencing scripts and assets from skills.
  - [skill/report/SKILL.md](skill/report/SKILL.md): the **report helper** — canonical end-of-session report format (Acceptance Criteria table, Meta-Data with ContextHub icons, Producer Actions, Notes, Conclusion) that every work-item skill renders as its final step. **Producer Actions** carries only actions the producer must take to complete the current stage (blocking only); routine workflow progression belongs in the Conclusion's `Ready for <next_action>` line and is normalised to `None needed` by the renderer (see [docs/dev/report-skill-reference.md](docs/dev/report-skill-reference.md)).
  - [skill/test-churn/SKILL.md](skill/test-churn/SKILL.md): the **test-churn / TDD-value analysis** skill — reproducible rewrite-ratio and test-growth evidence for any git repository (see [docs/dev/test-churn-skill-reference.md](docs/dev/test-churn-skill-reference.md)).
  - [skill/agent-log-review/SKILL.md](skill/agent-log-review/SKILL.md): the **agent-log-review** skill — analyse the latest pi session logs for repeated agent-confusion patterns and auto-file skill-improvement recommendations as work items (hybrid heuristics + one LLM call; see [docs/dev/agent-log-review-skill-reference.md](docs/dev/agent-log-review-skill-reference.md)).
  - [skill/skill-linter/SKILL.md](skill/skill-linter/SKILL.md): the **skill-linter** skill — scan `SKILL.md` and `AGENTS` documents for duplicated content and traceability noise, apply only safe fixes, and schedule a weekly read-only report (see [docs/dev/skill-linter-reference.md](docs/dev/skill-linter-reference.md)).
  - [skill/refactor/SKILL.md](skill/refactor/SKILL.md): the **refactor** skill — automated code-smell detection and remediation with identity-based dedupe, re-verification and twin suppression (see [docs/dev/refactor-skill-reference.md](docs/dev/refactor-skill-reference.md)).
  - [skill/doc-review/SKILL.md](skill/doc-review/SKILL.md): the **doc-review** skill — staged review of `README.md` and every linked document, rewriting documentation in place or reporting proposed edits (see [docs/dev/doc-review-skill-reference.md](docs/dev/doc-review-skill-reference.md)).
  - [skill/find-related/SKILL.md](skill/find-related/SKILL.md): the **find-related** skill — discover related work for a work item via Worklog search and file inspection, generating an auditable, compact related-work report (see [docs/dev/find-related-skill-reference.md](docs/dev/find-related-skill-reference.md)).
  - [skill/standup/SKILL.md](skill/standup/SKILL.md): the **standup** skill — agent-authored, TTS-friendly standup reports from the Herdr selection list (see [docs/dev/standup-skill-reference.md](docs/dev/standup-skill-reference.md)).
  - [skill/machine-hygiene/SKILL.md](skill/machine-hygiene/SKILL.md): the **machine-hygiene** skill — read-only host pressure diagnosis with approval-gated remediations (see [docs/dev/machine-hygiene-reference.md](docs/dev/machine-hygiene-reference.md)).
  - [skill/author-command/SKILL.md](skill/author-command/SKILL.md): the **author-command** skill — author a new agent-framework command per project conventions.
  - [skill/resolve-pr-comments/SKILL.md](skill/resolve-pr-comments/SKILL.md): the **resolve-pr-comments** skill — fetch GitHub PR review comments, propose fixes, and resolve threads after approval.
- plugins/: local agent framework plugins used by this repository.
- scripts/: repository maintenance and measurement helpers — [measure_agent_round_trips.py](scripts/measure_agent_round_trips.py) (per-session bash-call and non-bash time measure), [measure_finish_contention.py](scripts/measure_finish_contention.py) (finish lock-contention measure), [merge_pi_agent_config.py](scripts/merge_pi_agent_config.py) (non-destructive tracked pi config merge used by `install_pi.sh`), and other hygiene/install scripts.
- docs/dev/: development and release process documentation ([release-process.md](docs/dev/release-process.md), [release-tests.md](docs/dev/release-tests.md), [worktree-isolation.md](docs/dev/worktree-isolation.md), [worktree-bootstrap.md](docs/dev/worktree-bootstrap.md)). The skill-linter's rule set, report schema, exit codes and cron contract are documented in [skill-linter-reference.md](docs/dev/skill-linter-reference.md); the remaining-SKILL.md reduction (per-file sizes and evidence) is recorded in [skill-md-reduction-remaining-report.md](docs/dev/skill-md-reduction-remaining-report.md). For setting up a new project: [skills-script-paths.md](docs/dev/skills-script-paths.md#initializing-a-new-project-global-install) (global skills install via `scripts/install_pi.sh` — project repos need no `skill/` and must not receive copies of skill scripts). New projects get a project-local `AGENTS.md` reference structure (never a copy of the global file) via `scripts/init_project_agents.py` — see [project-agents-md.md](docs/dev/project-agents-md.md).
- Workflow.md: high-level workflow for using this repository.
- package.json: basic metadata used by tooling.

## Agent Status Lifecycle (SA-0MTFTFUIH000UWM9)

Agents must hold `status: in_progress` for the entire duration they are actively working on a work item (`actively worked => in_progress`). Releasing to `open` is only valid at a true handoff — completion, error/abort, or an open-ended session end with no in-session resume. Before any work-item mutation (create children, update description, wire deps, add comments) agents must hold the claim; after any in-session producer-approval resume they must re-claim first. The shared helper `skill/shared/status_lifecycle.py` enforces this via `StatusLifecycle.require_claimed(id)` (fail-closed `ClaimError` guard) and `StatusLifecycle.ensure_claimed`/`reclaim` (idempotent re-claim); `skill/plan/plan_helpers.py:plan_approval_gate --reclaim-if-open` adapts it for the plan approval gate. `StatusLifecycle` also manages worklog-dir resolution (`--worklog-dir` precedence: explicit > prefix-to-sibling scan > cwd chain) so lifecycle calls resolve the correct store regardless of caller cwd. Creation-time ownership resolution follows the [work-item repository ownership rule](docs/dev/work-item-ownership.md): every creation site resolves the owning repository through the shared `skill/shared/work_item_ownership.py` helper (`resolve_creation_target`) and targets `--worklog-dir <owning>/.worklog` — a work item is created in the repository whose code its acceptance criteria will change (a child created under `--parent` inherits the parent item's repository), and a discovered item belonging to another repository records `discovered-from:<origin-id>` in that repository's store, never the discovering one. See the StatusLifecycle sections in `skill/plan/SKILL.md`, `skill/implement/SKILL.md`, `skill/intake/SKILL.md`, `skill/audit/SKILL.md`, and `skill/effort-and-risk/SKILL.md`, and `docs/dev/worklog-sync.md`.

## Prerequisites

### Code Quality Linters (Optional)

The automated code quality review feature supports the following linters. Install them to enable quality scanning during audits:

| Language | Linter | Install command |
|----------|--------|-----------------|
| Python | [ruff](https://docs.astral.sh/ruff/) | `pip install ruff` |
| TypeScript/JavaScript | [ESLint](https://eslint.org/) | `npm install -g eslint` |
| Markdown | [markdownlint-cli](https://github.com/igmpaul/markdownlint-cli) | `npm install -g markdownlint-cli` |
| Shell | [ShellCheck](https://shellcheck.net/) | `apt install shellcheck` or `brew install shellcheck` |
| C# | [dotnet-format](https://github.com/dotnet/format) | Install [.NET SDK](https://dotnet.microsoft.com/download) |

If a linter is not available, the code quality check skips that language gracefully without errors.

## Release Process

Promoting changes from `dev` to `main` requires a human-reviewed merge.
See the full [release process documentation](docs/dev/release-process.md) for
the checklist and role definition.

Test verification during releases (and repeated audits/implement loops) is
routed through a per-repo cache so identical full-suite runs at the same git
state are not re-executed: use
`python3 skill/test/scripts/run_tests.py --json` (cached) and
`--summary` (read-only query). Typed profiles give fast feedback without losing
the full-suite evidence contract: `--type unit|smoke` (or a project-defined
type in `.pi/skills_extensions/test/extension.json`) runs a lighter profile,
while only `--type full` (the default) populates the audit-accepted full-suite
cache entry. See [`skill/test/SKILL.md`](skill/test/SKILL.md),
[`skill/test_cache.py`](skill/test_cache.py) and
[`docs/dev/release-tests.md`](docs/dev/release-tests.md).

The full-scope suite runs its resolved commands **concurrently** under the
existing bounded test-slot semaphore, and the gate cache is keyed **per
command** by that command's input closure (fail-closed to the whole-tree key
when a closure cannot be resolved); changes outside a command's closure leave
its cached verdict reusable while every changed input still re-runs the tests
that select it. The release gate runs a `--no-cache` true-full-suite backstop
per release, and identical `packages/shared/dist` builds are reused across
worktrees through a content-addressed build cache. The dev-push gate can also
be batched into an opt-in serialised merge queue (`IMPLEMENT_MERGE_QUEUE=1`) so
one full-suite run lands a whole batch of finished branches; see
[`docs/dev/merge-queue.md`](docs/dev/merge-queue.md),
[`docs/dev/test-skill-reference.md`](docs/dev/test-skill-reference.md) and
[`docs/dev/implement-skill-reference.md`](docs/dev/implement-skill-reference.md).

Suite and build subprocesses run on a **disk-backed `TMPDIR`** (resolved in
the precedence order documented in
[`docs/dev/test-skill-reference.md` §3](docs/dev/test-skill-reference.md#3-disk-backed-test-temporary-storage-and-the-inode-exhaustion-signature-sa-0mw2qed9m005fwok)),
so a host with many concurrent agents cannot exhaust the small tmpfs `/tmp`
inode budget (`ENOSPC` inside Playwright `createContext`, reported by the
gate as `reason: unparsed` / infrastructure). Stale
`pytest-of-<user>/pytest-*` roots are pruned automatically before full-scope
runs; see the same section for the operator remedy. The `TMPDIR`/prune work is
env-only and never changes suite command strings or cache keys.

Every push to `dev`/`main` is also gated by the pre-push hook, which runs the
full suite against **the pushed commit's tree** rather than the main checkout's
working tree. The hook forwards git's `<local_sha>` as
`run_tests.py --gate-commit <sha>`; the runner resolves a clean checkout that
holds that commit (the pusher's worktree when possible) and binds the verdict to
the pushed commit's **tree** SHA (`fingerprint_kind="tree"`), so a green
`scope: full` entry computed for any other state — including the main
checkout's own `HEAD` plus its dirty `.worklog/` churn, or a loose worktree
entry — cannot satisfy the gate, while a tree-keyed verdict recorded for the
same tree by another consumer (the finish gate) is reused instead of re-running
the suite. A push that loses the non-fast-forward race and is rebased onto the
advanced `dev` gets a new tree but the **same patch**, so the runner also keys
the verdict on the change set
(`fingerprint_kind="change_set"`, SA-0MWFJS9OL001ZTTC): the rebased push
serves the pre-race verdict (`reused_from_tree=<measured tree>`) instead of
paying for another full suite, while any content difference — ours or an
upstream change to a file the patch touches — is a miss and really runs. If no
clean checkout holds the commit, or the pushed tree SHA cannot
be computed, the push is refused and the message names the commit, the remote
ref, the remedy and the `TEST_SCOPE_SKIP=1` escape hatch. The gate prints the
tree it validated and the cache verdict (`gate-subject` / `gate-root` /
`gate-verdict`, including `cache_hit` and `cache_age_seconds`, on `stderr`),
and the hook mirrors the resulting cache entry into the main checkout so Step-9
`--summary` and audit F3 can consume it. `implement.py finish` resolves that
tree-keyed verdict for the would-be-commit tree **before** it takes the
exclusive main-checkout lock, so the ~5 min suite is never executed inside the
window that serialises concurrent finishes — the lock covers only commit →
fast-forward → push → ancestry assertion (SA-0MWFJS3820032YB4). See
[`docs/dev/test-skill-reference.md`](docs/dev/test-skill-reference.md#04-pre-push-gate-subject-binding-sa-0mvtrbt50005dueh)
and [`docs/dev/test-isolation.md`](docs/dev/test-isolation.md).

### Audit-rejected work is escalated to `critical`

A work item rejected by an audit — a genuine explicit `Ready to close: No`
verdict — is demoted to `open`/`plan_complete` **and escalated to `critical`
priority** in the same single CAS-guarded, readback-verified demotion write
(top-level and child items alike; it is the mirror of the `Yes`-path
`critical` → `high` lowering). A rejected item therefore ranks at the top of
`wl next` and blocks the next release at the ship skill's critical-items gate
(`check-critical-items.js`) until it is fixed. Non-demoting outcomes — a
cascade-demotion-suppressed `No`, an infrastructure-failure restore, a model
timeout, a parse failure and an aborted run — never change priority. See
[`skill/audit/SKILL.md`](skill/audit/SKILL.md) and
[`docs/dev/audit-skill-reference.md`](docs/dev/audit-skill-reference.md)
(priority normalisation, both directions).

### For Release Managers

Running a release does not require a work item — the `/skill:ship release`
action is work-item-exempt, so do **not** create a work item for the release.
This is separate from the automatic closure of `in_review` work items once the
release lands on `main` (Release Process step 12).

The canonical release script lives under the ship skill at
`skill/ship/scripts/release/merge-dev-to-main.sh` and is invoked via
`node skill/ship/scripts/run-release.js` (see [skill/ship/SKILL.md](skill/ship/SKILL.md)).

```sh
# Run a dry-run to preview the merge
node skill/ship/scripts/run-release.js --dry-run

# Execute the merge
node skill/ship/scripts/run-release.js

# Recovery: finish the post-release tail of an already-landed release
# (no merge, PR, tag, version bump or Code Freeze marker)
node skill/ship/scripts/run-release.js --finish-release <version>
```

If a release lands on `main` but its post-release tail never ran, do not re-run
the normal release (the existing tag trips the newly-created-tag gate, exit 14).
Use `--finish-release <version>`: it verifies the merge via
`verifyReleaseMerge()` and runs only the tail — notify, close work items, branch
cleanup and sync `dev` — idempotently for the closure. See
[docs/dev/release-process.md](docs/dev/release-process.md#partial-release-recovery---finish-release).

Branch cleanup never prunes `dev`, `main`/`master`, `develop` or the currently
checked-out branch, and the post-release `dev` sync is deterministic: when no
local `dev` exists it is recreated with `git checkout -b dev --track origin/dev`,
so a second remote advertising a `dev` branch cannot make the checkout ambiguous
and abort the tail.

Before merging, the release process runs local gates (worklog refs, audit
readiness, critical items, producer review, and the documentation gate —
exit 15, which blocks the merge when a release candidate item's shipped
capability has no documentation reachable from `README.md`; `--skip-doc-review`
is an emergency-only bypass). Tests are run locally before release; there is
no CI pipeline. After the gates pass, the script merges `dev` into `main`,
pushes the result, and records an audit comment in the worklog.

While a release runs, the ship skill sets a **Code Freeze marker** at
`.worklog/code-freeze.json` (contract WL-0MSBU4KMA004PKSR). The marker is
written before the gating checks and cleared on every exit path (success,
failure, abort, dry-run) via `try/finally` in `run-release.js` and an `EXIT`
trap in `merge-dev-to-main.sh`. While the marker is present, `implement.py`
refuses to start new implementation work (no `--force` bypass; fail-open on
missing/corrupt marker). A stale marker from a crashed release can be removed
manually by deleting `.worklog/code-freeze.json`.

## Getting started

1. Read the main workflow: [Workflow.md](Workflow.md).
2. Pick a folder to work in (e.g., `skill/` or `agent/`).
3. Follow the appropriate guide (see files inside each folder) to implement, test, and package your work.

## PR-based audit flow (Pi)

The audit helper supports PR mode in addition to work-item mode:

- Input can be a WL id (`SA-...`) or GitHub PR reference (`https://github.com/<owner>/<repo>/pull/<n>` or `<owner>/<repo>#<n>`).
- In PR mode, the helper resolves the related WL item from PR title/body (or uses explicit `--wl-id`, or optionally `--allow-create-wl`).
- The helper can prepare an ephemeral checkout, run autodetected build/tests, run audit via `pi -p --mode json "/audit <wl-id>"` (non-interactive, JSON-stream mode), and record audit text using `wl update --audit-text`.
- If build/tests and audit pass, it can present a merge offer and only merges when explicitly confirmed.

## Contributing

- Open an issue describing the change you'd like to make.
- Follow the relevant guide under `command/` for design and review steps.
- If adding a new skill, consider using the scripts in `skill/skill-creator/scripts` to scaffold and package it.

## Next steps / Suggestions

- Add example usage for each skill in `skill/` to make onboarding easier.

## License

See individual files for licenses. Some folders include a Licence.txt (for example: [skill/skill-creator/LICENSE.txt](skill/skill-creator/LICENSE.txt)).

---
If you'd like, I can commit this file, add a short changelog entry, or expand any section into more detailed docs.
