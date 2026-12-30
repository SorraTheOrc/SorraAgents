---
name: implement
description: "Write tests, docs, and code for a Worklog item via a deterministic workflow. Use when: 'Implement <id>'."
---

## Purpose

Deterministic workflow for completing a Worklog work item through tests, code
and docs, committed to `dev` and left `in_review`. The work-item id is required
(validate `<prefix>-<hash>`).

- Deep detail (guard matrices, rationale):
  [docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md)
  — never open the whole file; open only the section named in the
  [reference map](#reference-map-open-only-the-named-section) when its trigger fires.
- Intake/interview helpers: `intake`, `plan`, `interview`.
- [Tool output budget](../shared/tool-output-budget.md) — size before you read.

Security note — **protected branches** (`main`/`master`/`HEAD`) and **creating
PRs** require explicit operator permission; pushing to `dev` (Step 9) is
**pre-authorized** once build and tests are green (`finish` runs the full suite
once on a gated push, else changed scope).

Privacy note: avoid secrets/tokens/PII in comments or PR bodies.

## Best Practices

- Follow the steps in order; do not skip steps.
- **Testing is required — TDD preferred, not mandatory.** Write tests first
  whenever practical; test-after is permitted. If external constraints prevent
  complete tests, create harnesses/mocks/placeholders and document the
  limitation. **Do NOT write placeholder tests** — track unimplemented features
  in a work item.
### Background Job Etiquette

One completion-driven wait via `../shared/wait_for_job.py`; never poll with
`sleep N` ([etiquette](../shared/background-job-etiquette.md)).
- A red finish gate reports a `reason`; read it first
  (see the [reference map](#reference-map-open-only-the-named-section)). Keep
  changes focused on the ACs; never edit `dist/`/`node_modules/`; CLI/API work
  always provides JSON.

## Batching rule (round trips)

Each tool call is a full LLM turn. Batch independent work into one call:

- **One `bash` call for independent probes.** Chain them (`cmd1; echo ---; cmd2`)
  instead of one call per question; a second call is justified only when its
  input depends on the first result.
- **No per-file `read` when one command answers the question.** Use
  `rg -n '<pattern>' <paths>`, `rg --files -g '<glob>'`, `wc -l`, or
  `sed -n '<start>,<end>p' <file>`; read a file to edit it or when no command
  can answer.
- **One `wl --json` call per question** (`wl ac show <id> --json`,
  `wl show <id> --json`); never `wl list` without a search term and never
  several `wl` calls when one JSON answer covers the question.
- Cap probe output per the [tool output budget](../shared/tool-output-budget.md).

## Reference map (open only the named section)

`docs/dev/implement-skill-reference.md` is a lookup, not a read-through —
**never open the whole file**. Grep the exact heading
(`grep -n '^#* <heading>' docs/dev/implement-skill-reference.md`) and read
only that section's line range, only when its trigger fires:

| Trigger | Open only this section |
|---|---|
| `finish` refused a gate (`steps.*.reason`) | `### When \`finish\` refuses` and `## Gate failure diagnosis` |
| `finish` push race, local-dev advance or ancestry assertion | `### Relocated: Finish lock, verified sync and refusal recovery` |
| `IMPLEMENT_WORKTREE_PATH` / `confinement-check` refusal | `## Driven-child confinement enforcement (\`IMPLEMENT_WORKTREE_PATH\`) (SA-0MX0G26S4001V4VR)` and `### Pre-edit confinement extension (SA-0MX0G2AL0007WKPX)` |
| submodule re-sync mismatch comment | `### Worktree submodule re-sync (RISE-0MX62RNN4006XX1M)` |
| no-op finish refusal (`no_commit_no_signal`) | `### No-commit finalisation: refusal by default, \`--verification-only\` opt-in` |
| blocked item, auto-implementation ineligible | `## Auto-implementing blocking work items (SA-0MX0JBRKG007ZJ8Z)` |
| drive failure, child reset or reconciliation | `## Drive failure recovery: bounded finish attempts, reconciliation and reset` |
| dirty main checkout or orphaned stashes | `## Dirty main-checkout recovery playbook` |
| worktree cleanup or removal ownership | `## Worktree removal ownership (SA-0MVTE8XAJ002IUDR)` |
| cross-repo item / `## Code Root` | `## Cross-repo delivery checkout and code-root resolution` |
| `start` base ref or unpushed dev commits | `## Worktree base-ref resolution (\`start\`)` |

## Steps

1. Set status and safety gate

Claim with a **status-only** update via
`StatusLifecycle.update_status(<work-item-id>, "in_progress", assignee="<AGENT>")`
(or `implement.py start`); never pass `stage="in_progress"` (a status, not a
stage). Every transition goes through the shared `StatusLifecycle`
([../shared/status_lifecycle.py](../shared/status_lifecycle.py)); never ad-hoc
`wl update --status` (StatusLifecycle is the sole path). Working an item ⇒
`in_progress`; every abort/failure
resets `open` with `assignee=""`, and `finish` releases its claim on the
terminal write — `needsProducerReview` is the only persistent hold
([invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)).

**`startOn` is not a parking mechanism:** set it only for a real, time-based dependency, record `startOn clearing condition: <text>` when you do, and clear it when met — see the [startOn rule](../../AGENTS_GLOBAL.md#starton-real-time-based-dependencies-only).

> **Code Freeze gate:** `implement.py start <id>` checks the Code Freeze marker
> (`.worklog/code-freeze.json`) **before** claiming; an in-progress release
> refuses the run without changing the item (no `--force`; fail-open when the
> marker is missing/corrupt).

2. Safety gate: handle dirty working tree

`implement.py start` performs this gate automatically (a **Key-Files-aware**
gate). Run `git rev-parse --is-inside-work-tree` and
`git status --porcelain=v1 -b`.

**CRITICAL: Never stash, commit, or revert the user's uncommitted changes
without explicit permission** — they may be user-authored work. When
uncommitted changes exist, ask the operator how to proceed (commit, stash,
revert or abort); act only after the operator explicitly chooses.

- Dirty paths outside the description's Key Files are left untouched in the
  main checkout and a clean worktree is created from `HEAD`; a dirty Key File —
  or no Key Files section — asks the operator. `ignoreDirtyPaths` do not stop
  the gate. The gate protects the **main checkout** only; a linked worktree's
  dirty files are the agent's own work.

3. Stash hygiene gate (warn on orphaned stashes)

`implement.py start` inspects `git stash list`: stashes referencing an open
work item are matched, others are reported **orphaned** as a **WARNING**
(fail-open; `--allow-orphaned-stashes` acknowledges) and triaged per the
playbook — never delete a stash without explicit permission.
`scripts/hygiene_check.sh` reports **stale worktree debris** (trees outside
`.worklog/worktrees/`, or owned by a terminal item) with the operator-only
remedy `git worktree remove <path> && git worktree prune` — a notice, never an
exit-code change.

4. Understand the work item

Read the worklog `acceptance_criteria` table with
`wl ac show <work-item-id> --json`. Each criterion is an addressable row (`id`,
`text`, `status`): cite criteria by `id` and per-criterion status. **Fallback:**
a store without `wl doctor upgrade` has no `wl ac`; when it fails, read the
`## Acceptance Criteria`
prose from `wl show` (`shared/tree_coverage.py::fetch_acceptance_criteria`,
`source` is `table` or `prose`). **AC status is advisory:**
no skill gates closure on AC status — back-filled `unmet` rows are a progress
hint, not the completion test.

- **Rejected audits:** `wl audit-show <id> --json` + `wl comment list <id>
  --json`; act on the most recent rejection.
- **4.1 Definition gate:** clear scope, testable ACs, constraints and unknowns
  (missing `risk`/`effort` is auto-filled). On failure: reset to `open`, run
  the intake interview, ask whether to restart; ill-defined →
  `wl reviewed <id> true` and STOP.
- **4.2/4.3:** run `/skill:audit <id>` when a prior commit or an inconsistent
  status/stage suggests completion; search (`wl search <keywords> --json`) for
  a completed duplicate and close it or rewrite this item to the gaps.

5. Create a worktree from dev

> **MANDATORY — worktree requirement:** implement only in the worktree
> `implement.py start` creates from `dev`; never edit, commit or push from the
> main checkout (`finish` refuses changes outside the worktree).
>
> **`cwd` is not sufficient.** Assert the root before the first write:
>
> ```bash
> test "$(git rev-parse --show-toplevel)" = "$(pwd)" && test "$(git rev-parse --show-toplevel)" = "$IMPLEMENT_WORKTREE_PATH" || exit 1
> ```
>
> Never write through an absolute path under the main checkout (a sibling
> worktree is equally forbidden), and run `wl` worktree-safely with
> `wl --worklog-dir <main-checkout>/.worklog …`
> ([docs/dev/worktree-isolation.md](../../docs/dev/worktree-isolation.md)).
>
> **Cross-repo item (`## Code Root`)?** The worktree is created in the declared
> delivering checkout, not the worklog checkout — see
> [worktree isolation](../../docs/dev/worktree-isolation.md#cross-repo-items-the-code-root-declaration)
> and the [reference](../../docs/dev/implement-skill-reference.md#cross-repo-delivery-checkout-and-code-root-resolution).
>
> **`IMPLEMENT_WORKTREE_PATH` is enforced, not advisory.** Every
> `implement.py` subcommand passes one chokepoint in `_main` **before any
> phase runs** (hence before the first mutation): a driven child whose
> effective repository root is the main checkout, a sibling item's worktree or
> an unrelated repository is refused, naming its declared worktree, the
> offending root and the recovery rule. An unusable value (relative, empty,
> missing, not a linked worktree) fails closed; env unset is untouched. Query
> the same policy as JSON (exit non-zero when outside; a not-yet-created
> `--path` resolves through its nearest existing ancestor):
>
> ```bash
> python3 $(skill_path implement)/scripts/implement.py confinement-check [--path <target>]
> ```
>
> ([reference](../../docs/dev/implement-skill-reference.md#driven-child-confinement-enforcement-implement_worktree_path-sa-0mx0g26s4001v4vr))
>
> **The refusal is pre-edit, not only pre-command.** Driven children also load
> a bundled pre-edit extension (an explicit `-e`, which `--no-extensions` does
> not disable) that blocks a `write`/`edit` outside
> `IMPLEMENT_WORKTREE_PATH` **before** it lands, naming the worktree and the
> refused path. **Recovery:** re-target the edit inside your worktree and
> continue; `bash` redirects stay covered by the placement scan and finish gate
> ([reference](../../docs/dev/implement-skill-reference.md#pre-edit-confinement-extension-sa-0mx0g2al0007wkpx)).

> **`node_modules` is a worktree-local link farm:** `start` materialises
> per-package and nested symlinks (superseding the whole-directory symlink). **Do NOT run `npm install` inside a worktree** — it
> corrupts the shared install. Submodules initialise before `node_modules`
> (failures are a **WARNING**, never fatal), and `start` builds a missing/stale
> `packages/shared/dist`
> ([reference](../../docs/dev/implement-skill-reference.md#relocated-step-5--create-a-worktree-from-dev-and-branch-inside-it)).
>
> **Submodules are re-synced to the gitlinks `HEAD` records** on a created
> *and* a resumed worktree, and again after the `finish` recovery rebase
> (`_sync_submodule_worktrees`): a rebase rewrites the tree but never the
> submodule checkout, so without the re-sync the dev-push full suite measures
> stale submodule code and false-reds. Fail-open, but a mismatch is posted as
> a named work-item comment (submodule path, recorded gitlink, checked-out
> HEAD); a submodule carrying its own uncommitted changes is reported as
> unrestorable, never force-cleaned
> ([reference](../../docs/dev/implement-skill-reference.md#worktree-submodule-re-sync-rise-0mx62rnn4006xx1m)).

6. Implement

- **Write tests first** (TDD preferred) — at least one test file before
  editing implementation code; minimal, focused changes. External constraints
  prevent complete tests → harnesses/mocks/placeholders, documented.
- **Verifiable ACs:** satisfy the observable behaviour each criterion
  describes; never treat touching a listed file as meeting a behavioural AC,
  and record red-first/test-first evidence as a work-item comment (not an AC).
  Run the advisory lint `python3 $(skill_path shared)/ac_verifiability.py --work-item-id <id> --json`
  to flag bare-path, retired-symbol or red-first rows.
- **A clean, commit-less worktree is unfinished work** — `finish` refuses the
  terminal write, so produce the work the ACs require and re-run it.
- Open blockers/dependencies first; discovered work → resolve ownership first:
  create it in the repository
  [whose code its acceptance criteria will change](../../docs/dev/work-item-ownership.md)
  with `discovered-from:<work-item-id>`, using
  [`resolve_creation_target`](../shared/work_item_ownership.py) and
  `--worklog-dir`; a child under `--parent` inherits the parent's repository.
- With all ACs met: **build** (no errors), then validate via `/skill:test`
  ([test skill](../test/SKILL.md)); `run_tests.py` is the only runner that
  records the per-repo cache the audit reads. Update docs (not `CHANGELOG.md`).

**Auto-implementing blockers — opt out with `IMPLEMENT_NO_AUTO_BLOCKERS=1`.**
A blocked item's blocker B in the **same repository** is implemented to a
terminal stage (depth-first into B's own blockers), then the item resumes **in
the same invocation** — leaf `start`, `parent`, `drive`; no re-run. The walk
is **deterministic** (edge order, priority, creation time, id), **bounded**
(`max_depth` 8 / `max_visits` 32) and **cycle-safe** (`cycle_detected`, reason
`dependency-cycle`); a non-`plan_complete` blocker is planned first (failure →
`plan-failed`, `blocked_auto_implement`). Eligible only when non-terminal, not
soft-deleted, not `needsProducerReview`, not another agent's assignee, Code
Freeze permissive; an ineligible blocker stops recursion with
`blocked_auto_implement` (id + reason) — never a silent skip, and a failed
blocker session (`session-failed` / `blocker-not-terminal`) aborts the run.
The `--json` reports carry `auto_implemented` (ordered blocker ids with
outcomes), `blocked_auto_implement`, `cycle_detected`, `resumed_item`
(attempted item). Set `IMPLEMENT_NO_AUTO_BLOCKERS` (truthy
`1`/`true`/`yes`/`on`) for manual sequencing; `skip-blocked` /
`blocked_children` remain for ineligible blockers.
Contract:
[reference](../../docs/dev/implement-skill-reference.md#auto-implementing-blocking-work-items-sa-0mx0jbrkg007zj8z).

6.1. Parent recursion (epic/parent items only)

Drive every child in one invocation:
`python3 $(skill_path implement)/scripts/implement.py drive <parent-id>`.
`phase_drive()` spawns one fresh Pi session per child in that child's own
worktree, serial in dependency order, then advances the parent. The long-lived
driver, not the short-lived `start` subprocess, holds each child's per-child
lock for the session's whole lifetime (`IMPLEMENT_CHILD_LOCK_TOKEN`). Pane
flags (`--pane-sessions`, `--no-pane-sessions`, `--focus`/`--no-focus`,
`IMPLEMENT_DRIVE_PANE_SESSIONS=1`, `IMPLEMENT_DRIVE_ACTIVE=1`) are opt-in (need
`HERDR_ENV=1` + herdr) and fail-open to the headless `pi -p` spawner — the
default for the downtime worker, audit dispatch and CI. The report names
`children_driven`, `transport`, `pane_id`, `retained_panes`, `blocked_child`
and `blocked_pane`; a non-terminal blocker **whose blocker is ineligible for
auto-implementation** yields `skip-blocked` (an eligible blocker is
auto-implemented instead — see above). Manual
fallback: `implement.py parent <parent-id>`;
`--infra-retry-limit N` (5; 2 s doubling to a 30 s cap) bounds retries. Failure
recovery:
[reference](../../docs/dev/implement-skill-reference.md#drive-failure-recovery-bounded-finish-attempts-reconciliation-and-reset).

7. Automated self-review

Build and lint; fix issues.

8. Optional refactor step

`python3 $(skill_path refactor)/scripts/refactor.py <work-item-id>` fixes
session-introduced smells; pre-existing ones become REFACTOR work items
(`--no-refactor` skips)
([refactor skill](../refactor/SKILL.md)).

9. Commit, Push to dev and mark in_review

- **Plain leaf flow — run the finish with the deferral flag:**
  `python3 $(skill_path implement)/scripts/implement.py finish <work-item-id> --keep-worktree`.
  `finish` builds, tests (full once if gated, else changed), commits, pushes
  to `dev`, verifies post-push and marks it `in_review`; terminal write/assignee
  release are its **last** lifecycle action. `--keep-worktree` (or `IMPLEMENT_KEEP_WORKTREE=1`)
  defers worktree removal; driven children never pass it
  (`IMPLEMENT_DRIVE_ACTIVE=1` defers).

  **A foreground `finish` outlives the Bash-tool timeout.** The full-suite gate
  medians ~24 min, so a foreground call cut off at the tool timeout (300–1800 s)
  leaves the run incomplete and relaunching duplicates it. Start it once in the
  background (`nohup … > /tmp/finish.log 2>&1 &`), wait once with
  `wait_for_job.py --pid … --log /tmp/finish.log --timeout …`, and before any
  relaunch check `pgrep -af 'implement.py finish <id>'` — never start a second
  `finish` for an item whose first process is still alive.

  **One bounded wait — never a retry loop.** `finish` waits **inside the call**
  for the main-checkout lock (default 15 minutes,
  `IMPLEMENT_FINISH_LOCK_TIMEOUT`; `0` = fail-fast). A lost push race rebases
  and **rebuilds** before the retry push; a rebuild failure **fails closed**
  (no push, item reset `open`), so no stale gitignored artefact such as
  `packages/shared/dist` is measured.

- **Batch remediation (deferred tests, one full suite at the end):** for a
  multi-item remediation batch, finish each item with
  `IMPLEMENT_MERGE_QUEUE=1 python3 $(skill_path implement)/scripts/implement.py finish <work-item-id>`.
  Each item still commits and runs its fast changed-scope validation, but does
  **not** run the full suite or push: it is enqueued in
  `.worklog/merge-queue.json` and keeps its status until the batch verdict.
  After every item in the batch is enqueued, run the lander once:
  `python3 $(skill_path implement)/scripts/merge_queue.py --json drain`. It
  merges the queued commits in deterministic order into a dependency-provisioned
  temporary worktree, runs the single full-suite gate bound to the merged tree
  (tree-keyed so the pre-push gate serves the cached verdict), lands the merged
  commit on `dev`, verifies the landed tree hash, and marks each landed item
  `in_review`. A red batch resets only the failing item to `open` and re-gates
  the rest. See [merge-queue.md](../../docs/dev/merge-queue.md).
- **No-op finish:** no item-attributable commit ⇒ refusal
  (`steps.commit.reason = "no_commit_no_signal"`), item released `open`; an
  interrupted-push re-run attributes the prior-run commit. A commit-less tree
  is **unfinished**: re-enter it, produce the ACs' work, re-run `finish`.
  Opt-in: `start <id> --verification-only` (recorded in
  `.implement_state.json`) and `finish <id> --verification-only` (a no-op push,
  "no changes"). `drive`/`phase_parent` mark a `no-work`/`verification-only`
  child `not-finalisable` — no `finish`, parent not advanced.
- Build → test → commit, in that order.
- **Add the `## Impact` sentence before finishing:** one sentence describing the user-experience impact
  (not a technical summary) in a newly completed item.
- **Do NOT create a Pull Request to `main`.** Push the branch into `dev`
  (`git push origin HEAD:refs/heads/dev`, or `pushToDev()` from
  `$(skill_path ship)/scripts/ship.js`); only `main`/`master`/`HEAD` are
  protected. The pre-push `wl sync` refuses from a worktree: sync from the main
  checkout, then push with
  `WORKLOG_SKIP_PRE_PUSH=1 git push origin HEAD:refs/heads/dev`.
- **Worktree removal ownership.** A plain leaf session removes its own tree
  with `implement.py cleanup <work-item-id>` as its **last** bash command; a
  driven child (`IMPLEMENT_DRIVE_ACTIVE=1`) — **do not remove your own
  worktree** — `implement.py drive` removes it after exit; a parent/parent-phase
  flow (`phase_parent`) removes each child's tree in its subprocess. Removal is
  deferred by ownership, not a raw `git worktree remove`
  ([reference](../../docs/dev/implement-skill-reference.md)).

  **Why rebuild?** `dist/` is gitignored.
- **Close your response with:** `<work-item-id>: <concise-summary>` then
  `Work committed to dev`, followed by `</end_session>` on its own line as the
  very last line — nothing after it. Without `finish`, mark `in_review` via
  `StatusLifecycle.update_status(<work-item-id>, "completed", stage="in_review")`
  — never after `finish` returns.

Full finish contract:
[reference — finish and push](../../docs/dev/implement-skill-reference.md#relocated-finish-lock-verified-sync-and-refusal-recovery).

## Final step: standardized end-of-session report

Render the report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature acceptance criteria) — paste it verbatim into your final response, then close with `<work-item-id>: <concise-summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name implement --headline "<1-3 sentence summary>" --ac "Worktree created | implement.py start | met" --ac "Build and tests green | build/test output | met" --ac "Commit pushed to dev | git log | met" [--producer-actions "<blocking, current-stage actions only>"] [--next-action <review|plan|implement|...>]
```

## Final cleanup step: remove the retained worktree (plain leaf sessions)

A plain leaf session that ran `implement.py finish <work-item-id>
--keep-worktree` (or `IMPLEMENT_KEEP_WORKTREE=1`) owns its tree's removal: run
`python3 $(skill_path implement)/scripts/implement.py cleanup <work-item-id>
--json` after the end-of-session report, as the session's **very last** bash
command. It ran inside `finish`, before the terminal write: a
`retained_dirty`/`retained_non_terminal` outcome is a reported retention —
never force it (no force switch). Driven child and parent/parent-phase
sessions do **not** run `cleanup` here.
