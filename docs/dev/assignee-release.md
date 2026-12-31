# Assignee release: ownership, session backstop and stale-claim reaper

A non-empty `assignee` is a **scheduling hold** — `wl next` skips a held item,
so an item left on a lingering agent claim is invisible to dispatch. The
canonical statement lives in
[AGENTS_GLOBAL.md](../../AGENTS_GLOBAL.md#assignee-release-invariant) and is
cross-referenced here rather than restated:

> any code path that claims an `assignee` must release it on every terminal
> outcome; `needsProducerReview` is the only persistent hold, so no assignee
> — including the producer identity (`Map`) — is ever left behind as a
> lingering claim.

This document is the reference for *how* that invariant is enforced across
three layers, and what each layer guarantees (SA-0MW0F91KN004J06U).

## The hold model: why is this item not dispatching?

Three mechanisms can keep a work item out of `wl next`; only one is a
**persistent** hold:

| Mechanism | Set by | Effect | Cleared / released by |
|---|---|---|---|
| `assignee` (non-empty) | a session claim | `wl next` skips the item | every terminal outcome; `release_session_claim`; the TTL reaper (§1–§3) |
| `startOn` in the future | `wl update <id> --start-on <iso>` | `wl list` / `wl next` exclude the item | `wl update <id> --start-on ""` once the time-based condition is met |
| `needsProducerReview` | `wl update <id> --needs-producer-review true` | the only **persistent** hold | the producer clears the flag |

### `startOn` — a time-based hold only

`startOn` is the earliest instant the item may be worked on (default
`createdAt`). It is only for a real, time-based dependency — an external event
with a known date, a release/maintenance window, or a dependent system's
availability — never for:

* "not scheduled yet" (leave `startOn` at its default and use priority),
* "deprioritised" (set `--priority`),
* "waiting on another work item" (`wl dep add` or a `--parent` child),
* "needs producer review" (`--needs-producer-review true`), or
* "do not dispatch during this session" (hold the `assignee` claim).

The full policy lives in
[AGENTS_GLOBAL.md](../../AGENTS_GLOBAL.md#starton-real-time-based-dependencies-only).

**Clearing obligation.** A hold must record its concrete clearing condition
when it is set, in a comment carrying the marker
`startOn clearing condition: <text>`; it must be cleared with
`wl update <id> --start-on ""` — and a comment naming the satisfied condition
— the moment that condition is met. A met-but-uncleared hold is a defect, not
a neutral state.

**Machine check.** `scripts/check_start_on_holds.py` (wired into
`scripts/hygiene_check.sh`) reports every non-deleted item whose `startOn` is
in the future and either exceeds a configurable horizon (default 90 days) or
records no clearing condition. It is read-only and fail-open: an empty,
missing or unreadable store reports `skipped` and exits `0`.

**Motivating case (RCA).** `CG-0MWR0BG9H007AFNU` (*Engine gap: scene-space
guard over the episode manifest*, Tableau-Card-Engine) was created on
2026-11-21 with `startOn` set to **2027-06-01** and a comment promising to
clear it "when the build epic is created". The precondition was satisfied
within days — the build epic `CG-0MWNFVLYT003M7XF` and the backlog
`CG-0MWPY2ECE002P2NH` both reached `in_review`/`completed` — but the hold
remained set roughly six months later, hidden from `wl list` / `wl next`.
Later sessions force-claimed it with `--force-start-on` instead of clearing
it. The check above exists so this cannot recur silently.

## 0. The identities that appear in `assignee`

Every non-empty assignee is a **claim** released on every terminal outcome.
The producer's persistent hold is the `needsProducerReview` **flag**, never an
assignee (SA-0MW7QTAHW0030FGV):

| Identity | Written by | Meaning | Released? |
|---|---|---|---|
| `Map` (`WORKLOG_PRODUCER_ASSIGNEE`, `PRODUCER_ASSIGNEE_DEFAULT`) | the producer / intake creation | the producer identity — a claim while a session is active | yes — every terminal outcome, the session backstop and the TTL reaper |
| the dispatcher-claim family: legacy `dispatcher` (`DISPATCHER_ASSIGNEE_DEFAULT`) and the skill-derived `Audit (D)` / `Implement (D)` / `Plan (D)` / `Intake (D)` / `Risk-effort (D)` (`DISPATCHER_CLAIM_ASSIGNEES`) | the herdr downtime dispatcher, when it auto-dispatches an item | "an agent is on it" | yes — every terminal outcome, and the TTL reaper |
| any other value (`implement`, `plan`, `audit`, …) | an agent session | an agent claim | yes — every terminal outcome, and the TTL reaper |

An item also counts as held when it carries `needsProducerReview`. That flag
is the **only** sanctioned persistent hold: a release clears the assignee and
leaves the flag untouched, so a review item stays observable for the producer
after its claim is released.

The dispatcher originally claimed with `Map`. An auto-dispatched claim was then
indistinguishable from the producer identity: sessions preserved it, the reaper
never reaped it, and the item was stranded as a scheduling hold with no agent
working (WL-0MVR8GDJ3008WY3Y was the first casualty). The identity is now a
closed family — the skill it started in the claim (e.g. `Implement (D)`, the
`(D)` marker recording who set the claim) plus the legacy `dispatcher` literal
still carried by in-flight items — single-sourced on both sides of the split:

- Python: `skill/shared/claim_release.py` (`DISPATCHER_ASSIGNEE_DEFAULT`,
  `DISPATCHER_CLAIM_ASSIGNEES`, `DISPATCHER_CLAIM_FAMILY`,
  `is_dispatcher_assignee`, `should_release_assignee`);
- TypeScript: `DISPATCHER_ASSIGNEE` / `dispatcherClaimAssignees` /
  `isDispatcherAssignee` in ContextHub's
  `packages/herdr/src/assignee-identities.ts`, which also makes the dispatch
  gates (`isAssigneeHeld`) and the all-held-window attribution treat the claim
  as free rather than held.

Both predicates normalise the same way (trim the ends, collapse internal
whitespace, casefold), so the Python and TypeScript sides agree on the whole
value set. A dispatcher claim therefore behaves exactly like an agent claim
here: it is never a protected hold and never a bypass of any gate. The legacy
`dispatcher` value stays readable (deprecated for new writes) until in-flight
items age out. A `Map` claim behaves the same way for release purposes —
leaving it behind after a run strands the item, which is why every terminal
outcome releases it.

## 1. The lifecycle transition (`StatusLifecycle`)

`skill/shared/status_lifecycle.py` releases **any non-empty claim** on
**every** exit path by default:

| Exit path | Release |
|---|---|
| success (`completed`, optional stage) | yes |
| exception / rollback | yes |
| `restore_on_exit=True` (read-only analysis skills) | yes |

Two claims are covered:

- the `assignee=` the context manager set on entry (its own hold);
- a claim **observed on entry** that the run did not set itself — the
  workflow pre-claim (`AGENTS_GLOBAL.md` step 1 claims *before* a skill runs).
  Before this widening that hold survived the skill's own terminal transition.

The decision uses the one predicate,
`skill/shared/claim_release.py::should_release_assignee`, so the lifecycle and
the backstops below can never disagree about what a claim is.

**Released:** every non-empty assignee, including the producer identity
`Map` and every member of the dispatcher-claim family (§0). **Preserved:** the
`needsProducerReview` flag — the sole persistent hold. A release never clears
it, so a review item remains observable for the producer after its assignee is
released.

**Opt-out:** `preserve_assignee_on_exit=True`, for a deliberate scheduling
hold or a caller that restores a pre-existing assignee itself (the
`verify_context_reduction` restore). A call site that passes it must say why in
an inline comment.

### Direct durable writes: `StatusLifecycle.update_status`

Not every skill terminal transition goes through the context manager: a
prose-only skill (`plan`) calls `update_status` directly, `tree_coverage`
advances the AC-coverage stage that way, and `effort-and-risk` restores the
captured status in a `finally` block. Relying on an explicit `assignee=""` at
each of those call sites meant one omission reintroduced the hold — the exact
failure the producer review caught on the `plan` skill
(SA-0MW0F91KN004J06U).

`update_status` is therefore the **single release choke point** as well:

- a transition to any status other than the active-work status
  (`in-progress`) is a terminal outcome of the run, so the item's current
  claim is released in the same `wl update`;
- the claim is read first (`wl show`); when the item cannot be read the
  transition still goes ahead — the release is a backstop, never a
  precondition;
- `assignee=<value>` writes that value verbatim and disables the automatic
  release (the caller manages the hold);
- `needs_producer_review=True` in the same write still releases the assignee:
  the flag is the persistent hold, and the release never clears it;
- `release_assignee=True/False` forces or forbids the release (the
  `StatusLifecycle` context manager passes `False` on its own exit paths,
  which it has already decided, so `preserve_assignee_on_exit=True` can never
  be second-guessed there).

`StatusLifecycle.update_status(id, "open", stage="plan_complete")` therefore
leaves a plan item unheld even though the skill never entered the context
manager.

### Raw terminal writes and early exits (audit skill)

The audit runner's terminal lifecycle transitions are raw
`StatusLifecycle`-free `wl update` commands, so each one carries
`--assignee ""` explicitly (the `Yes` advance, the `No` demotion, the
cascade-suppressed restore and the infrastructure-failure restore). Its
`_phase_gate` early-return paths — the fresh-skip, the pre-flight refusal and
the launch-context / scope / `--code-root` / divergent-checkout validation
errors — return before the claim and the terminal lifecycle, so `cmd_issue`
releases the audited item's claim itself via `_release_gate_claim`: the shared
`should_release_assignee` predicate (`_release_assignee_flags`), a raw
`wl update <id> --assignee ""` write, and a `wl show` readback that forces a
non-zero exit when the release did not apply. A pre-run dispatcher claim
(`Audit (D)`) therefore cannot survive a skipped or refused audit, and
`needsProducerReview` is never touched (SA-0MXPAOAJQ0098CO5).

### Ownership rule

A terminal transition may clear **any** assignee, not only the identity of the
run performing it. This is deliberate: the workflow's pre-claim is made by the
agent *before* the skill runs, and a dead session's claim is indistinguishable
from a live one at transition time. Protection against clobbering a live
sibling comes from elsewhere:

- the release fires **only on the transition the run itself performs**;
- the invariant *actively worked ⇒ `status: in_progress`*
  (SA-0MTFTFUIH000UWM9) keeps live work claimed;
- the session backstop (below) releases only the identity it owns;
- the reaper (below) only touches claims idle longer than a TTL.

## 2. Session backstop (`release_session_claim` / `signal_release`)

A session can end without ever reaching a lifecycle exit: an interrupting
`SIGINT`/`SIGTERM`, a timeout, an abort, or a workflow that simply stops. Two
helpers in `skill/shared/claim_release.py` close that window:

- `release_session_claim(work_item_id, …)` — releases **this session's** claim.
  The session identity comes from `IMPLEMENT_AGENT_NAME`,
  `WORKLOG_AGENT_NAME`, `AGENT_NAME` or `PI_AGENT_NAME`; when one is set it is
  the ownership guard, so a finishing run can never clear a concurrently live
  sibling's claim. With no identity configured it releases any claim (the
  operator-approved ownership rule); deleted items stay untouched and the
  `needsProducerReview` flag is never cleared.
- `signal_release(work_item_id, …)` — a context manager that installs temporary
  `SIGINT`/`SIGTERM` handlers, releases the claim, and terminates with the
  conventional `128 + signum`. Previous handlers are restored on a normal exit.
  Used by the read-only `refactor` and `find-related` lifecycles, which
  otherwise die without an exit hook.

**Where the backstop runs.** The end-of-session report
(`skill/report/scripts/render_report.py <id>`) — every skill's final step —
invokes `release_session_claim` after rendering, so a session that never
reached a terminal lifecycle step still leaves its item unheld. Opt out with
`--no-release-claim`. The release is best-effort: a failure is reported but
never breaks the report.

**CLI:**

```bash
python3 skill/shared/claim_release.py release <id> [--reason ...] [--json]
python3 skill/shared/claim_release.py reap [--ttl-hours N] [--dry-run] [--json]
```

**Residual window.** `SIGKILL` cannot be caught. A process killed by `SIGKILL`
with no surviving supervisor writes nothing, so its claim survives until the
reaper's TTL expires (§3) or an operator releases it.

## 3. Stale-claim reaper (`reap_stale_claims`)

A TTL-bounded sweep for claims orphaned by a dead session. It runs after a
successful `wl sync` on two normal-operation paths
(SA-0MXQ494MI000JBS8):

- the Python sync helper `skill/shared/worklog_sync.py` (every skill that
  syncs at start-up), reported as `sync_worklog()["reaper"]`;
- the committed post-pull hook `.githooks/worklog-post-pull`, which runs the
  Node `wl sync --if-idle` on every main-checkout checkout/merge/rewrite and
  then invokes `skill/shared/claim_release.py reap`. Every hook run appends
  one JSON line (timestamp, exit code, full report) to
  `.worklog/logs/claim-reaper.log`, so each sweep is observable even when it
  releases nothing.

| Property | Behaviour |
|---|---|
| TTL | default **24 h**; `WORKLOG_CLAIM_REAPER_TTL_HOURS` or `reap_stale_claims(ttl_hours=…)` |
| Scope | claims on **non-terminal** items only |
| Never touched | the `needsProducerReview` **flag** (never cleared), `completed`/`done`/`deleted` |
| Age source | Worklog's dedicated claim timestamp `claimedAt` (see [The claim timestamp](#the-claim-timestamp-claimedat)); `updatedAt`/`activityAt` are ignored. An item with no parseable `claimedAt` has an unknown age and is never released |
| Reporting | machine-readable `{"ttl_hours", "scanned", "released_count", "released": [{id, previous_assignee, age_hours}], "skipped": {...}}` plus one comment per release naming the previous assignee |
| Idempotent | a second pass is idempotent — it finds nothing to release |
| Disable | `WORKLOG_CLAIM_REAPER=0`, `sync_worklog(reap_stale_claims=False)` |
| Failure | best-effort — logged and reported as `sync_worklog()["reaper"]`, never downgrades the sync |

Dry-run (`--dry-run`) reports candidates with age and writes nothing.

The reaper releases the **claim** only; it never rewrites `status`/`stage`. A
stale `in-progress` item therefore keeps its status — that downgrade is the
job of `wl sync`'s claim-hold TTL (§ below), which runs against the shared
row. The two mechanisms are complementary and deliberately keep their own
responsibility: the reaper clears an assignee nothing is maintaining any more,
while the sync claim-hold prevents a stale row from *overwriting* a live
claim.

The reaper shares `should_release_assignee` with §1 and §2, so the claim
semantics cannot drift between them.

### Early-warning drift check (`scripts/check_claim_drift.py`)

`scripts/check_claim_drift.py`, wired into `scripts/hygiene_check.sh`
(SA-0MXQ494MI000JBS8), is the read-only early-warning counterpart to the
reaper. It reports two drift classes:

| Finding | Condition |
|---|---|
| `stale_dispatcher_claim_no_live_evidence` | an `in-progress` item with a **dispatcher-family** assignee (imported from `claim_release.is_dispatcher_assignee`: `Implement (D)`, `Audit (D)`, `Plan (D)`, `Intake (D)`, `Risk-effort (D)` and legacy `dispatcher`), older than `--max-age-minutes` (default **30**), with no matching live herdr pane and no live claim lock |
| `no_dispatch_comment` | a non-terminal item carrying a non-empty `assignee` with no dispatch/start trace comment (`Auto-dispatched`, `running /skill:`, `Implementation started`, `Session start`, or `Session ID:`) |

Evidence rules:

- **Live pane** — a record in `herdr pane list` whose `agent` is present and
  whose agent status is not `done`/`exited`, and whose `label` or title
  carries the item id (the shared ContextHub liveness predicate).
- **Live lock** — `<worklog>/locks/child-<id>.lock` whose kernel `flock` is
  held, or whose recorded pid is alive (the `work_item_lock.py` contract; file
  existence alone is never liveness evidence).
- **Claim age** — Worklog's `claimedAt`. A store that does not expose it yet
  falls back to the later of `activityAt`/`updatedAt` (reported as
  `age_source`); that legacy clock can be reset by a sync merge so it may
  under-report but never over-reports.

Fail-open: an unreadable store reports `skipped` and exits `0`; an unavailable
pane inventory suppresses the pane-dependent class rather than guessing "no
pane"; an ambiguous lock probe is treated as a live holder. Findings exit `1`
and raise the hygiene script's warning exit, but the check never releases a
claim — the remedy is `wl update <id> --assignee ""` (or the reaper/backstops).

### The claim timestamp: `claimedAt`

The reaper must not mistake a `wl sync` merge (or an automatic re-sort) for
claim activity. `updatedAt` and `activityAt` cannot serve as the idle clock
because any semantic field diff — including the `sortIndex` churn of
`SA-0MVE34D9B005TUYJ` — re-stamps them: a checkout that syncs more often than
the TTL resets the clock of a dead claim every round and never reaps it
(**SA-0MW0JI376007RON7**).

Claim age therefore comes from Worklog's dedicated `claimedAt` work-item
timestamp, surfaced by `wl show --json` and `wl list --json`:

| Property | Rule |
|---|---|
| Set | when `assignee` becomes non-empty, or changes to a different value (the instant of that write) |
| Cleared | when `assignee` is cleared (`wl update <id> --assignee ""`) |
| Never touched by | status/stage/priority/description/title/tags/parent edits, comments, `wl sync` merges, automatic re-sort, or GitHub import bookkeeping |
| Scope | one timestamp per item — it belongs to the current claim, not to a history of claims |
| Consumers | `claim_age_hours()` in `skill/shared/claim_release.py` (TTL reaper) and `claimAgeMs()` in `ContextHub/packages/herdr/src/hydrator.ts` (grace window); `updatedAt`/`activityAt` never affect claim age |

`claim_age_hours()` computes `now - claimedAt`. An item with no parseable
`claimedAt` has an unknown age: `reap_stale_claims()` records it under
`skipped["unknown-age"]` rather than releasing blind or treating a
merge-stamped `updatedAt` as fresh. Because the clock changes only with the
assignee, a long-running session that keeps advancing its item's status/stage
does not refresh it — a claim older than the TTL is genuinely stale.

**Migration / backfill rules for existing stores:**

- The Worklog schema migration adds a nullable `claimedAt TEXT` column to
  `workitems`.
- Existing rows carrying a **non-empty** `assignee` are backfilled once with
  the best available legacy clock — the later of `activityAt` and `updatedAt`
  (`max(activityAt, updatedAt)`, either may be NULL) — so a claim already stale
  under the old clock stays stale at migration time while a recently made
  claim is not reaped immediately.
- Rows with an **empty** `assignee` keep `claimedAt = NULL`; there is no claim
  to age.
- Backfilled values are never refreshed by a later sync, re-sort or lifecycle
  write; from the migration onward only an `assignee` change moves the field.

**Where the field lives.** Worklog persistence, the schema migration,
`wl sync` / `wl re-sort` preservation and the herdr hydrator consumer are
ContextHub (Worklog) changes; this repository consumes `claimedAt` in
`claim_release.py` and documents the invariant here.

### Why the reaper and `wl sync`'s claim-hold TTL are different

`wl sync`'s `syncClaimHoldTtlHours` (ContextHub, default 24 h — see
[worklog-sync.md](worklog-sync.md#held-claims-survive-background-syncs))
prevents a *stale row overwriting a live claim* during import, and downgrades a
claim older than the TTL. The reaper does the complementary job: it releases a
claim nothing is maintaining any more (and never touches status/stage). The two
share the TTL idea, not the mechanism, and this repository does not require any
ContextHub change for the reaper.

## 4. Historical backlog: what is and is not cleaned

The release rule applies to **outcomes**, not to history. Existing
`completed`/`done` items holding any assignee are left as they are:

- they are **not dispatch-blocking** (`wl next` does not offer terminal
  items), so clearing them would be cosmetic;
- rewriting hundreds of historical rows would obscure the audit trail for no
  scheduling gain.

The one-off cleanup in SA-0MW0F91KN004J06U therefore released only the three
then-current **non-terminal** holds that were blocking dispatch, each read back
through `wl show` to prove the item was dispatchable again.

## 5. Configuration summary

| Variable | Default | Meaning |
|---|---|---|
| `WORKLOG_PRODUCER_ASSIGNEE` | `Map` | the producer identity (not a release exemption — every terminal outcome releases it) |
| `WORKLOG_CLAIM_REAPER_TTL_HOURS` | `24` | reaper idle-hours threshold |
| `WORKLOG_CLAIM_REAPER` | enabled | `0`/`false`/`no`/`off` disables the post-sync hook and the post-pull hook reaper |
| `WORKLOG_REAPER_TIMEOUT` | `120` | per-run wall-clock bound (seconds) for the post-pull hook reaper |
| `IMPLEMENT_AGENT_NAME` / `WORKLOG_AGENT_NAME` / `AGENT_NAME` / `PI_AGENT_NAME` | unset | the session's own identity (session-backstop ownership guard) |

## Tests

- `tests/test_assignee_release_all_skills.py` — the table-driven matrix for
  every skill terminal entry point. Every row is seeded twice: an **externally
  pre-claimed agent assignee** (the workflow pre-claim) and the **producer
  identity `Map`** (the stranded case from SA-0MW7QTAHW0030FGV). It includes
  the prose-only `plan` row, the read-only callers that release through a
  direct `update_status` (`effort-and-risk`), and the audit rows for both the
  terminal verdicts and the `_phase_gate` early-return exits (fresh-skip
  and the validation/pre-flight refusals, `audit-gate-early-exit`).
- `skill/audit/tests/test_audit_runner_lifecycle.py` — the audit gate-exit
  release cases: dispatcher claim released on fresh-skip and refusal exits,
  `needsProducerReview` preserved, no write when the claim is already empty,
  a failed release forcing a non-zero exit, and the release consulting
  `should_release_assignee` (SA-0MXPAOAJQ0098CO5).
- `skill/shared/test_status_lifecycle.py` — the widened lifecycle release
  (externally set claim, failure/rollback, `restore_on_exit`), the release of
  the producer identity `Map`, `needsProducerReview` flag preservation, **and**
  the `update_status` choke point (terminal write, claim status, explicit
  assignee, `release_assignee` opt-out, unreadable item).
- `tests/test_effort_and_risk_e2e_status.py` — the direct-write release
  against a real `wl` store (pre-claim → run → empty assignee, status/stage
  preserved).
- `skill/shared/tests/test_claim_release.py` — predicate (the full
  dispatcher-claim family: accepted and rejected values, case and whitespace
  normalisation), session backstop, interrupting signal (real store), reaper
  release/idempotence/preservation, the `dispatcher` and `Implement (D)` claim
  identities (released, never protected, review flag preserved), the release
  of the producer identity `Map` on both a normal and a
  `needsProducerReview` item, **and** the claim timestamp
  (`SA-0MXQ48ZMJ007Y6TB`): a merge stamp (`updatedAt`/`activityAt` refreshed to
  now) does not reset an old claim, a fresh `claimedAt` protects it, a
  status/stage change or same-assignee write leaves the timestamp alone, a
  reassignment restarts the clock, a cleared assignee clears it, a comment
  does not refresh it, and an item without `claimedAt` is skipped as
  `unknown-age` rather than released blind.
- `skill/shared/tests/test_worklog_sync.py` — the post-sync reaper hook.
- `tests/test_check_claim_drift.py` — the drift check's pure evaluation and
  CLI fixtures: live-pane, live-lock, orphan, fresh, no-dispatch-comment and
  fail-open cases.
- `tests/test_post_pull_claim_reaper.py` — the post-pull hook runs the reaper
  after a successful sync, logs every run and honours `WORKLOG_CLAIM_REAPER=0`.
- `skill/report/tests/test_render_report.py` — the end-of-session backstop.
- `tests/test_assignee_release_docs.py` — this documentation and the canonical
  invariant wording.
