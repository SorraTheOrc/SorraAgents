Core principles for AI Agents working with work-items tracked in Worklog (wl) and the workflow to follow when completing tasks.

- **NEVER write or edit code without an explicit instruction to use the implement skill** (`/skill:implement <id>`). Non-implement invocations (e.g. `/intake`, `/plan`, `/audit`) must complete their own workflow and STOP — they must not proceed to implementation. When implementation IS authorized, always follow the implement skill's instructions exactly: worktree lifecycle, build → test → commit order (never reverse), and the StatusLifecycle status transitions.
- Tasks require a work-item id; if not provided, ask for one to be created or get permission to create one.
- When asked to complete a task, follow the workflow below: claim, define, plan, decide, implement, update, repeat, end.
- Do NOT ask unnecessary questions. Check existing information first before asking.
- Ensure excellent test coverage with every test serving a meaningful purpose. TDD is preferred but alternatives permitted; see the implement skill for testing guidance. If requirements are unclear, seek clarification.
- Reasonable assumptions are OK but must be documented in the work-item and communicated on completion.
- Do not stop working on a task until you hit an explicit gating step.
- A task is not complete until all acceptance criteria are satisfied, all tests pass, and the work-item is ready for review. Use the `audit` skill to verify before marking as ready.
- If you discover a blocker, create a new work-item, record the blocking relationship, and start working on it. **Driven sessions (`IMPLEMENT_DRIVE_ACTIVE=1`): a red first `finish` gate you did not cause → triage (create the work item, record the block) → STOP** — never `implement.py start` the new item, never edit its (or any) worktree.
- When complete, report back concisely with relevant links (work-item id, commits, PRs).

<!-- WORKFLOW: start -->

## Workflow for AI Agents

If you already have a current work-item id, continue using it; otherwise ask the operator to create one or get permission to create one.

1. **Claim** — `wl update <id> --status in_progress --assignee <agent>`.
   Audit tier claims status-neutrally (assignee-CAS `--if-assignee ""`; stays completed/in_review); non-empty assignee = scheduling hold — see the [Assignee release invariant](#assignee-release-invariant).
2. **Define** — `wl show <id> --children --json`; verify clear goal + testable ACs; advance stage `intake_complete`.
3. **Plan** — break into sub-tasks; `wl create --parent <id> --issue-type <type> --priority <level> --json`; advance stage `plan_complete`.
4. **Decide** — `wl next --json`; recurse into children until reaching a leaf item; if none remain, go to End session. (`/skill:implement <parent>` recurses automatically.)
5. **Implement** — see [Implement the work-item](#implement-the-work-item) below.
6. **Update** — close with `<WIP-id>: <summary>`.

   Work committed to dev

   Do not suggest next steps.
7. **Repeat** — return to step 4.
8. **End session** — inform operator, summarize remaining tasks, clean up worktrees.

> **Push policy:** Push only to `dev` — never to `main`. [ship skill](/home/rgardler/.pi/agent/skills/ship/SKILL.md) / `skill/ship/scripts/release/merge-dev-to-main.sh` promotes `dev` to `main`; see [docs/dev/release-process.md](/home/rgardler/projects/SorraAgents/docs/dev/release-process.md).

> **Do NOT close the work-item at this stage.** Closed only after the `dev`→`main` release. "Close a work item" means stage `in_review` or mark `completed` — NOT a release. Agents SHOULD NOT push directly to `main` unless explicitly authorized.

## Implement the work-item

**MANDATORY — worktree requirement:** all implementation MUST happen in the worktree created by `implement.py start <WIP-id>`; `cd` into `.worklog/worktrees/wl-<WIP-id>-<slug>` and make ALL changes there — never edit, commit, or push from the main checkout; `implement.py finish` refuses if it detects changes outside the worktree. **`cwd` is not sufficient:** before the first edit, a child/driven session MUST verify its worktree root and ensure every write/edit path resolves inside it — e.g. `test "$(git rev-parse --show-toplevel)" = "$IMPLEMENT_WORKTREE_PATH"` for a driven session, or compare `git rev-parse --show-toplevel` against the `.worklog/worktrees/wl-<WIP-id>-<slug>` path; an absolute path under the main checkout writes outside the worktree even when `cwd` looks right. Never `cd` to the main checkout to edit: `wl` reads the main checkout's `.worklog`, so run it worktree-safely as `wl --worklog-dir <main-checkout>/.worklog …`. `phase_parent`/`drive` fail closed when a driven child's work lands outside its worktree — in the main checkout **or another item's linked worktree** (belongs to that item's session; never write it). See the [implement skill](/home/rgardler/.pi/agent/skills/implement/SKILL.md) and [docs/dev/worktree-isolation.md](/home/rgardler/projects/SorraAgents/docs/dev/worktree-isolation.md).

> **Worktree hygiene:** run `scripts/hygiene_check.sh` periodically to detect orphaned stashes and dirty main checkouts; when `implement.py start` warns about orphaned stashes, triage them using the [recovery playbook](/home/rgardler/.pi/agent/skills/implement/SKILL.md#dirty-main-checkout-recovery-playbook) — never stash or delete stashes without explicit operator permission.

### Epic/parent items — one session per child

When `/skill:implement <parent-id>` is invoked on a work item that has children
(an epic), implement each child in its **own Pi session** with a clean context
window — do not run every child in a single accumulating session. The session
for a child loads only that child's work-item description, acceptance criteria,
and relevant context.

- **Serial, dependency order.** Children are still implemented serially with
  blocking items first; session isolation does not relax the ordering.
- **One worktree each.** Worktree isolation per child is preserved alongside
  session isolation — see the worktree requirement above.
- **Session logging.** Each new session comments on the child work item with
  its session id (`<agent_action> - Session ID: <pi_session_id> - <path_to_sessions_log>`),
  per the **Session logging** rule below.
- **End, then continue.** End a child's session before starting the next
  child's session: summarise the remaining tasks and clean up the worktree.
- **Error isolation.** A failure in one child's session does not affect the
  other children's sessions; the parent phase reports which children
  succeeded and which failed.
- **Parent last.** Only after **all** child sessions have reached a terminal
  stage is the parent advanced to `in_review`.

<!-- WORKFLOW: end -->

## Work-item completion conventions

- **`## Impact` is required on newly completed items.** Before advancing a work item to `in_review`, add an `## Impact` section to its description: **one sentence describing the user-experience impact** — what a user can now do, see, or stop worrying about — not a technical summary of what was built. Standup reports quote it verbatim, falling back to the item's user story when the section is absent.
- **Existing completed items are deliberately not retrofitted.** The convention applies to items completed from now on; rewriting already-completed descriptions is intentionally out of scope.

## CRITICAL RULES

- **Write in UK English.** All written output must use UK English spelling (e.g. "colour" not "color", "organise" not "organize").
- Use wl for ALL task tracking — never markdown TODOs or task lists.
- Never write directly to `.worklog/worklog-data.jsonl`; use `wl` commands only.
- A child may be closed independently; a parent only once all children closed, blockers resolved, ACs met, and a Producer approved.
- Keep work-items up to date — update descriptions, ACs, stages, comments throughout the lifecycle.
- Every work-item must have a clear goal (user story) with measurable, testable ACs.
- When writing content, escape only backticks; use Markdown formatting as needed.
- Never commit without: a work item association, a clean build, and the changed-scope test gate passing (build → test → commit order, never reversed); the full suite is enforced at the dev-push gate, so a red tree is never pushed.
- Always record the commit message and hash in a comment on the relevant work item(s).
- If push fails, resolve and retry until it succeeds.
- When displaying a work-item ID, always include the title: `Title Text (ID)`.
- **Session logging:** on new Pi session or work item, comment the worklog item via `wl comment add <id> --comment "<agent_action> - Session ID: <pi_session_id> - <path_to_sessions_log>" --author "<agent_name>" --json`.

## Important Rules

- wl is the primary source of truth; only source code is more authoritative. Always use `--json` for programmatic use. New work items discovered during work → `wl create`: child if blocking (`--parent <current-id>`), else `discovered-from:<current-id>` in the description. Check `wl next` before asking what to work on.
- **Work-item repository ownership:** a work item is created in the repository whose code its acceptance criteria will change — never in the repository whose checkout merely discovered it. A discovered item that belongs to another repository is created in **that** repository's worklog with `discovered-from:<origin-id>` recorded for traceability, never in the discovering repository. The shared ownership-resolution helper (`skill/shared/work_item_ownership.py`, `resolve_creation_target`) is the source of truth for resolving the owning repository; follow the [cross-repository creation procedure](/home/rgardler/projects/SorraAgents/docs/dev/work-item-ownership.md) (`wl sync` before and after creation from inside the target repository root, guarded by `assertDataFileInCwdRepo`).

## Recovering from a wiped/corrupt worklog database

If the worklog database is wiped or corrupt (e.g. a mistaken `wl import`):

1. **Run `wl init`** — this reinitialises the worklog store with a fresh database. It is the canonical recovery path.

> **WARNING:** `wl import` is **destructive** — it replaces the entire store. Use it only with a verified export/backup; an accidental import can wipe thousands of items.

If `wl init` alone does not restore the data you need (e.g. when working from a backup rather than a fresh store), check for pre-migration snapshots:

- `.worklog/backups/worklog.db.<timestamp>` — automatic pre-upgrade snapshot; restore by copying into place, then `wl init`.

## Local skill extensions

A project may augment a global skill from its repo via
`.pi/skills_extensions/<skill>/`: optional `SKILL_PREFIX.md` /
`SKILL_POSTFIX.md` (prose before the first / after the final step) and
`extension.json` (machine-readable script data). Absence is a no-op;
extensions are additive and cannot weaken safety/gating steps — see
[docs/dev/skill-extensions.md](/home/rgardler/projects/SorraAgents/docs/dev/skill-extensions.md).

## Assignee release invariant

A non-empty `assignee` is a **scheduling hold** (`wl next` skips a held item), so a claim left behind after a run ends makes the item invisible to dispatch. The canonical statement — skill docs and lifecycle references cross-reference this wording rather than restating their own copies:

> any code path that claims an `assignee` must release it on every terminal outcome; `needsProducerReview` is the only persistent hold, so no assignee — including the producer identity (`Map`) — is ever left behind as a lingering claim.

The shared `StatusLifecycle` helper (`skill/shared/status_lifecycle.py`) releases **any non-empty assignee** on **every** exit path by default — the `completed` transition, the exception/rollback path and `restore_on_exit` alike. It covers the assignee it sets on entry *and* a claim it merely observed there (the workflow's step-1 claim), so a pre-existing claim cannot survive its terminal transition. The producer identity `Map` is released like any other claim; `needsProducerReview` is the **only** persistent hold, represented by that flag and never cleared by a release. The downtime dispatcher's claim is an agent claim, not a hold — the skill-derived `Audit (D)` / `Implement (D)` / `Plan (D)` / `Intake (D)` / `Risk-effort (D)` values (`DISPATCHER_CLAIM_ASSIGNEES`) plus the legacy `dispatcher` literal form one dispatcher-claim family (`is_dispatcher_assignee`), all released and reaped alike, the legacy value deprecated for new writes. The predicate lives once in `skill/shared/claim_release.py` (`should_release_assignee`), shared with the backstops below. The one documented opt-out is `preserve_assignee_on_exit=True`, whose legitimate uses are a deliberate scheduling hold and the `verify_context_reduction` restore; a call site that passes it must explain why in an inline comment.

Two backstops cover sessions that never reach a lifecycle exit: `release_session_claim` (the end-of-session report and the `signal_release` SIGINT/SIGTERM guard), and a TTL-bounded (default 24 h), idempotent `reap_stale_claims` sweep hooked into the worklog sync path, which releases claims idle beyond the TTL, recording each as a comment naming the previous assignee. Neither clears the `needsProducerReview` flag nor touches a `completed`/`deleted` item. Reference: `docs/dev/assignee-release.md`.

## startOn: real time-based dependencies only

`startOn` is the earliest instant an item may be worked on (default `createdAt`). A future-dated item is excluded from `wl list` / `wl next` unless `--include-not-started` or `--starts-before <iso>` is passed, so an invented hold silently hides work. Clear a hold with `wl update <id> --start-on ""`.

Set it **only** for a real, time-based dependency — an external event with a known date, a release/maintenance window, or a dependent system's availability. Worked example: a migration waits for the vendor's API v2 on 2026-03-02. A *sequencing* dependency must be an explicit edge (`wl dep add` / `--parent`), never a `startOn`.

| Do not use `startOn` for … | Use instead |
|---|---|
| "not scheduled yet" | leave `startOn` at `createdAt`; order by `--priority` |
| "deprioritised" | `--priority` |
| "waiting on another work item" | `wl dep add` / `--parent` |
| "needs producer review" | `--needs-producer-review true` |
| "do not dispatch during this session" | hold the `assignee` claim; release on exit |

**Clearing obligation:** record the concrete condition when setting a hold, in a comment as `startOn clearing condition: <text>`; clear it (with a comment) the moment it is met — a met-but-uncleared hold is a defect. `scripts/check_start_on_holds.py` (in `scripts/hygiene_check.sh`) flags a future hold over 90 days or with no clearing condition. Motivating case: `CG-0MWR0BG9H007AFNU` was held to 2027-06-01 from 2026-11-21 though its precondition was met within days. Full model: [docs/dev/assignee-release.md](/home/rgardler/projects/SorraAgents/docs/dev/assignee-release.md).

## Stage vs Status distinction

Two lifecycle axes, managed independently:

- **`status`** — lifecycle (open, in-progress, completed). Only set `completed` when formally closed (post-release).
- **`stage`** — workflow progress (idea, intake_complete, plan_complete, in_review, done). **`in_progress` is a *status*, never a *stage*.** When advancing to `in_review`, also set `status` to `completed`.
- **Epics/parent items:** once all children are terminal, advance the parent's `stage` to `in_review`.

## work-item Types

`--issue-type`: bug, docs, feature, task (tests/refactoring), epic (large feature with subtasks), chore (maintenance/deps/tooling).

## Priorities

- critical — security, data loss, broken builds
- high — major features, important bugs
- medium — default, nice-to-have
- low — polish, optimization

## Test-failure triage policy

Before `in_review`, the full suite is enforced by the dev-push gate and cached for audits; triage gate-reported failures into critical `test-failure` items ([triage skill](/home/rgardler/.pi/agent/skills/triage/SKILL.md)). **All tests must pass before a push to `dev` succeeds** — don't run ad-hoc full suites during implementation (slot contention).

## Test execution policy

Agents must **never** invoke test commands directly — no ad-hoc `pytest`, `npm test`, `vitest`, `node --test`, or equivalent invocations. **Every agent-initiated test run goes through the test skill** (`/skill:test`, `run_tests.py`), covering full/changed scope and unit/smoke types. **No exceptions** — automated infrastructure gates (pre-push hook, `implement.py finish`, audit F3 cache miss) are out of scope.

## Background job etiquette

Long-running background processes (audit, build, release, batch test) follow
the shared [background-job etiquette](/home/rgardler/.pi/agent/skills/shared/background-job-etiquette.md):
launch → prepare other work → one completion-aware wait with progress via
`skill/shared/wait_for_job.py` → collect. Fixed `sleep N` polling of background
processes is deprecated.

## Tool output budget

Never `cat` a generated artefact — project it with `jq`; cap searches and keep
each tool result to ~10 KB. See the shared
[tool-output budget](/home/rgardler/.pi/agent/skills/shared/tool-output-budget.md).

## Work-Item Management

Run `wl --help` / `wl <cmd> --help` for full docs (create, update, comment, close, dep, sync, github import/push, plugins). **NEVER run `wl list` without a search term** — use `wl list <term> --json` (substring, matches filenames/paths/ids) or `wl search <keywords> --json` (FTS).

## Coding Disciplines

1. **Think Before Coding** — Don't assume; state assumptions, push back, stop when confused and ask.
2. **Simplicity First** — Minimum code that solves the problem; nothing speculative.
3. **Surgical Changes** — Touch only what you must; match style; mention dead code, don't delete it.
4. **Repository Boundaries** — Don't edit `.pi/`, `skill/`, `command/`, or agent-infrastructure dirs unless explicitly instructed; report issues via work item/comment.
5. **Goal-Driven Execution** — Define success criteria and loop until verified; state a brief plan (`1. [Step] → verify: [check]`).

## Skill invocation map (hidden helper skills)

Skills with `disable-model-invocation: true` (internal helpers / always invoked explicitly) do **not** appear in the session's available-skills block; they remain invocable via `/skill:<name>` or orchestrating scripts — do not reimplement their logic inline.

| Skill | How it is invoked | Purpose |
|---|---|---|
| `triage` | test skill's scripts (`check_or_create.py`) | Search/create critical `test-failure` work items |
| `find-related` | `/skill:find-related <id>` | Discover related work for a work item |
| `effort-and-risk` | `/skill:effort-and-risk <id>` (plan/implement) | Produce effort/risk estimates |
| `speak` | `/skill:speak <text>` or `./scripts/speak.sh` | Generate audible speech from text |
