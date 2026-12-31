# Worklog sync (`wl sync`) behavior notes

This document covers `wl sync` behavior that skill scripts and agents should
know, especially failure modes on unusual repositories.

## Author-identity gate

`wl sync` refuses to merge incoming worklog-data commits unless every author
on the remote tracking ref (`refs/worklog/remotes/<remote>/worklog/data`,
scanned since `.worklog/last-synced-ref`) passes the author-identity gate. The
gate keeps foreign and incident-era history out of the project store
(SA-0MUJ2VMF7000UHCX).

### What the gate accepts

A commit author is accepted when its email:

- matches the store's configured `user.email` (trimmed, case-insensitive), or
- appears verbatim in the project's `syncAllowedAuthors` allow-list in
  `.worklog/config.yaml`.

An **empty author email is always refused**, even with
`--allow-foreign-author`. The allow-list is deliberately **exact-email** only:
a YAML list of non-empty strings, with no wildcards and no allow-all entry.
Incident-era sentinel identities (`t@t.com` and the other emails in
`scripts/check_git_identity.py::INCIDENT_ERA_EMAILS`) must never be added to
it — regression coverage pins this in `tests/test_author_gate_allowlist.py`.

`pi@local` is allow-listed for this project (SA-0MVGSB63F00803HK): it is the
framework identity used by agent checkouts, so their worklog-data commits
merge instead of stranding every local Worklog mutation (incident
SA-0MVB57M02008QPJS).

### When the gate refuses

The refusal names the remote tracking ref and each offending commit hash and
author email, for example:

```
Refusing to merge worklog data from refs/worklog/remotes/origin/worklog/data: 1 incoming commit(s) fail the author-identity gate.
- 4617ae25a: author email 'pi@local' does not match configured user.email 'you@example.com'
```

Data already merged is not re-gated: the scan starts at
`.worklog/last-synced-ref`, so an offending commit that is an ancestor of that
ref has converged and no longer blocks (as with `4617ae25a` above).

Remediation, in order of preference:

1. **Fix the checkout identity** (ongoing fix). Set the canonical identity the
   store expects, verify it, then re-run `wl sync`:

   ```bash
   git config --local user.email "you@example.com"
   git config --local user.name  "Your Name"
   git config user.email          # verify
   python3 scripts/check_git_identity.py --repo-root .   # pre-flight guard
   wl sync
   ```

2. **Allow-list a legitimate identity** (project-scoped, reviewable fix). If a
   known identity (for example the agent framework's `pi@local`) legitimately
   authors worklog-data commits for this project, add it to
   `syncAllowedAuthors` in `.worklog/config.yaml`, keeping the list
   exact-email. Regression coverage: `tests/test_author_gate_allowlist.py`.

3. **One-time escape hatch** (incident remediation only). Merge a single
   inbound batch authored by an identity that is not — and should not be —
   allow-listed:

   ```bash
   wl sync --allow-foreign-author
   ```

   This bypasses the foreign-email comparison for that run only. It never
   bypasses the empty-email gate and it does not modify the allow-list.

`scripts/check_git_identity.py` runs before `wl sync` in the pre-push hook and
from `scripts/install_pi.sh`, so a mismatched local identity surfaces as an
actionable error instead of a cryptic refusal (SA-0MUJ2VMF7000UHCX). For
install/sync setup see [`scripts/install_pi.sh`](../../scripts/install_pi.sh)
and §9.4 step 4 of [`docs/dev/test-isolation.md`](test-isolation.md).

## Worklog-dir resolution for skill scripts

Skill scripts (intake, find-related, effort-and-risk, audit, implement) shell
out to the `wl` CLI. The `wl` CLI resolves `.worklog` relative to the caller's
cwd, so shared skill helpers inject `--worklog-dir` with this precedence
(implemented in `skill/shared/status_lifecycle.py`):

1. **Explicit `--worklog-dir` value** (from a CLI flag / caller)
2. **Prefix-to-sibling scan** — the work-item id prefix (e.g. `OSL`) is matched
   against `SIBLING_SCAN_ROOT/*/.worklog/config.yaml`, so a non-SorraAgents
   item resolves to its own project's store even when the harness cwd is the
   framework repo
3. **cwd chain** — `<cwd>/.worklog`, git root, nearest initialized ancestor
4. **No flag** — `wl` resolves from cwd (failures surface real error detail)

This means skill scripts resolve the correct worklog store regardless of which
directory they are invoked from.

For **creation**, ownership is decided by the
[work-item repository ownership rule](work-item-ownership.md): an item belongs
in the repository whose code its acceptance criteria will change. Creation
sites resolve the owning store through the shared helper
`shared.work_item_ownership.resolve_creation_target` and pass it as
`--worklog-dir`. When creating an item in another repository by hand, `wl sync`
**before and after** creation from inside the target repository root — the
`assertDataFileInCwdRepo` repo-context guard refuses a sync whose data file
lives in a different git repository than the cwd (see
[work-item ownership](work-item-ownership.md) and
[worklog cross-project protection](worklog-cross-project-protection.md)).

## Post-pull sync hooks (portable wrappers + central install)

Every framework project commits three git hooks — `.githooks/post-checkout`,
`post-merge`, `post-rewrite` (all `worklog:post-pull-hook:v1`) — that delegate
the post-pull sync to the shared script `.githooks/worklog-post-pull`. The
wrappers resolve that script **portably** and in this order
(SA-0MVK1Q30O0067NXX):

1. **Repository-relative** — `<git rev-parse --show-toplevel>/.githooks/`
   `worklog-post-pull` (falling back to `dirname "$0"`), i.e. the project's own
   committed copy. This is the normal path and needs no per-machine install.
2. **`$HOME/.config/pi/.githooks/worklog-post-pull`** — the central install
   `scripts/install_pi.sh` creates (an executable symlink to the framework
   repo's committed `.githooks/worklog-post-pull`), kept as a second candidate
   for machines/projects without a local copy.
3. **No-op** — one line on stderr naming both attempted locations, then
   `exit 0`. A missing script must never fail the git command: a hook that
   exits 127 aborts `git checkout`, `git merge` and `git worktree add` — and
   because `wl sync` syncs through a temporary worktree, an aborting hook also
   breaks `wl sync` itself.

No committed hook contains a hard-coded per-user path, so the hooks work on any
username, a clean machine and CI. Every resolution step is best-effort and
silent (`git rev-parse` errors are discarded) because hooks inherit git's
environment, which earlier incidents showed can carry stray `GIT_DIR`/`GIT_*`
values (SA-0MUIZSXEY008NGR8).

`scripts/install_pi.sh` still installs the central script (idempotent,
`PI_SKIP_HOOK_INSTALL=1`-gated) and still warns (fail-open) — but only about
**legacy or forked** wrappers that `exec` a literal absolute path, since those
still break on a machine where that path is absent; the committed wrappers
never trigger the warning.

### Where the sync runs, and where it does not

`.githooks/worklog-post-pull` runs `wl sync` from the **main checkout** only:

- it exits immediately when `WORKLOG_SKIP_POST_PULL=1` (bypass variable);
- it exits when the working directory path contains `tmp-worktree-` — the
  temporary worktree `wl sync` itself creates for its git operations, so a
  hook-triggered sync can never recurse into `wl sync`;
- it exits inside a **linked worktree** (`git rev-parse --git-dir` differs from
  `--git-common-dir`), so creating a feature worktree never starts a sync;
- it is fail-open when neither `wl` nor `worklog` is on `PATH`.

`wl sync` therefore completes its push step on a host without the central hook
install, with no `WORKLOG_SKIP_POST_PULL=1` or `core.hooksPath=/dev/null`
workaround. Regression coverage: `tests/test_githooks_portability.py`.

### Finish's main-checkout hygiene steps bypass this sync

`implement.py finish` runs several git hygiene steps against the **main
checkout** — `_fast_forward_local_dev_for_push` (checkout + fast-forward
merges), `_sync_parent_branch` (`merge --ff-only`) and `_restore_repo_state`
(checkout / pull). These steps run with the post-pull sync bypassed: the
`WORKLOG_SKIP_POST_PULL=1` / `WORKLOG_SKIP_POST_CHECKOUT=1` environment **and**
`git -c core.hooksPath=/dev/null`, so neither the committed hooks nor a hook
reached from a non-`core.hooksPath` location can start a blocking `wl sync`
(incident SA-0MX90WZKU008BIRT — a `post-checkout` hook's `wl sync` stalled a
finish git step for >9 minutes). Full contract:
[implement-skill-reference.md — Hook-free main-checkout hygiene](implement-skill-reference.md#hook-free-main-checkout-hygiene-sa-0mx9foyp2003i05z).

**The bypass is not a licence to skip the pre-push gate.** Only the
post-checkout / post-merge / post-pull sync hooks are bypassed, and only for
those hygiene steps: `finish`'s `git push` to `dev` keeps its `pre-push` hook
running — the full-suite dev gate (`.githooks/pre-push`) must execute on every
dev push. Doc-hygiene pin: `tests/test_implement_skill_doc_hygiene.py`.

### Bounding the hook's sync (timeout, tuning and recovery)

The hook's sync is **bounded** (SA-0MXAWIJUT001A18P). Before this change a
hook-triggered `wl sync` could stall on the worklog-ref fetch while
holding `.worklog/worklog-data.jsonl.lock`, so every other `wl` writer blocked
behind it until its 30 s lock timeout. The bound covers the whole
`wl sync` invocation — the ref fetch, merge, export and push alike — because
the hook cannot reach inside the `wl` binary.

- **Default bound:** 120 s, roughly 30× an observed healthy sync (~5 s) and
  far below the 10-minute-plus hang seen in the incident.
- **Tuning knob:** `WORKLOG_SYNC_TIMEOUT` — a positive integer number of
  seconds. A non-numeric, empty or zero value falls back to the 120 s default
  rather than disabling the bound. Raise it for a very large store or a slow
  link:

  ```sh
  # Hook runs inherit the caller's environment, so export it before the git
  # operation that fires the hook:
  WORKLOG_SYNC_TIMEOUT=300 git checkout dev
  ```

- **On expiry:** the hook snapshots the sync's own descendant tree (portable
  `ps`), then sends `SIGTERM` and, after a one-second grace, `SIGKILL` to the
  whole tree so no orphaned `git fetch` keeps `.git/FETCH_HEAD.lock`. Where
  `ps` is unavailable only the direct `wl` child can be signalled — the same
  residual limitation the plan's `perl alarm` fallback would have had.
- **Fail-open:** the hook still exits **0** on a timeout (and on any sync
  failure), so a slow or stalled sync never aborts the `git checkout`,
  `git merge` or `git worktree add` that triggered it. A timed-out sync is a
  *skipped* sync; the next checkout/merge retries it.
- **`--if-idle`:** a hook-triggered sync passes `--if-idle`, so a contended
  lock skips immediately (exit 0) instead of queueing behind a hung one for
  its 30 s lock timeout. The sync also runs with `GIT_TERMINAL_PROMPT=0`,
  `GIT_ASKPASS=/bin/true` and HTTP low-speed limits so it can never block on a
  credential prompt.

**Diagnostic.** On expiry the hook writes exactly one actionable stderr line
naming the timed-out `wl sync`, the bound and `WORKLOG_SYNC_TIMEOUT`, the fact
that the killed process held the worklog store lock, and — when the process
tree makes it resolvable — the hung child command (for example `git fetch
origin +refs/worklog/data:...`). A successful sync stays silent.

**Lock recovery.** The hook never unlinks `.worklog/worklog-data.jsonl.lock`
itself: forcing a lock it does not own could steal a live session's lock.
Because the killed process is gone, the next `wl` write reclaims the lock
automatically — `acquireFileLock` removes a same-host lock whose holder PID is
dead — so **no `wl unlock` is needed** after a bounded timeout. The residual
case is a lock whose holder is still alive or lives on another host; only then
inspect and remove it explicitly:

```sh
wl unlock            # inspect the holder
wl unlock --force    # remove it, once the holder is known dead
```

**Not bounded here:** the `wl` **binary** itself still runs `wl sync`
unbounded, so a manually invoked `wl sync` (outside the hook) can still hang.
That gap is tracked upstream in `WL-0MXB2H10H006BYTQ`; do not infer a
binary-level guarantee from this hook bound.

Regression coverage: `tests/test_githooks_portability.py`
(`test_hung_sync_is_bounded_and_lock_is_reclaimable`,
`test_timeout_diagnostic_names_the_hung_command`,
`test_real_wl_write_reclaims_a_dead_pid_lock`).

## `wl sync` on a repo with no commits (unborn HEAD)

`wl sync` pushes worklog data through a temporary git worktree created from
`HEAD`. A repository with **no commits yet** has an unborn `HEAD`, so git
cannot create the worktree and `wl sync` fails with a cryptic git error.

**Failure mode (documented behavior):** `wl sync` (with push) fails with an
actionable message naming the cause and remedy:

```
✗ Sync failed: Cannot sync: this repository has no commits yet, so git cannot
create a temporary worktree from HEAD. Create an initial commit first
(e.g. `git commit --allow-empty -m "chore: initial"`), or run
`wl sync --no-push` to keep worklog data local.
```

**Remedies:**

- Create an initial commit, e.g. `git commit --allow-empty -m "chore: initial"`,
  then run `wl sync` again.
- Or run `wl sync --no-push` to keep worklog data local (SQLite) without
  pushing to git. Work items remain persisted locally; sync to git can be
  done later once the repo has commits.

Normal sync behavior on repos with commits is unchanged.

### Implementation notes

- The guard lives in `withTempWorktree` in the worklog package
  (`src/sync.ts` / the compiled `dist/sync.js` runtime artifact), which
  translates the unborn-HEAD `git worktree add` failure into the actionable
  message above. It only fires when the worktree would be built from local
  `HEAD` (no remote worklog ref to build from).
- **Fragility on npm upgrades:** the patch is applied directly to the
  installed runtime artifact (`dist/sync.js`) with a parity edit to the
  source (`src/sync.ts`). A future `npm install -g worklog` upgrade will
  overwrite `dist/sync.js` and silently drop the guard. After upgrading the
  worklog package, re-apply the patch (or verify the source change is
  shipped upstream). Regression coverage: `tests/test_wl_sync_no_commits.py`.

## Recovering a corrupt remote worklog ref (empty object)

A bare mirror's `refs/worklog/data` can end up pointing at a **zero-byte
(truncated) object**, typically after an interrupted write or an unclean host
shutdown. Because git must walk the object to advertise and verify the ref,
every fetch/push that touches it fails, and the connectivity check in
`receive-pack` rejects *unrelated* pushes to the same remote — so `wl sync`
and plain `git push` both fail even though the local store is healthy.

**Symptom.** Ref enumeration and fetch fail on the corrupt object, and `wl
sync` aborts at the pull step:

```
$ git -C <remote>.git for-each-ref
error: object file <remote>.git/objects/c0/c4efa… is empty
fatal: missing object c0c4efa… for refs/worklog/data
$ wl sync
Local state: N work items, M comments
Pulling latest changes from git…
✗ Sync failed: …
```

**Diagnosis.** Resolve the ref, run a full fsck, and look for 0-byte loose
objects:

```bash
git -C <remote>.git rev-parse --verify refs/worklog/data   # broken tip
git -C <remote>.git fsck --full                            # names the empty/corrupt objects
find <remote>.git/objects -type f -size 0                  # the 0-byte objects
```

Note the valid worklog-data commits the remote *still holds* (fsck usually
reports them as dangling). The local `.worklog/worklog.db` (SQLite) is the
authoritative store and is independent of this damage — confirm it is intact
with `wl status`.

**Repair** (destructive on shared infrastructure — **operator authorisation and
a verified backup are mandatory**):

```bash
# 1. Back up the bare mirror (copy, do not move).
cp -a <remote>.git /tmp/<remote>.bak
git -C /tmp/<remote>.bak fsck --full           # verify the backup is readable

# 2. Retarget the ref to a valid worklog-data commit already present.
#    The empty object carries no recoverable history, so this is a retarget,
#    not a data extraction. Prefer the newest history-bearing tip.
git -C <remote>.git update-ref refs/worklog/data <verified-tip>

# 3. Remove the empty objects named by fsck.
rm <remote>.git/objects/<xx>/<rest>             # for each 0-byte object

# 4. Confirm the repair.
git -C <remote>.git fsck --full                 # no empty/corrupt/missing objects
git -C <remote>.git for-each-ref refs/worklog   # resolves cleanly

# 5. Reconcile and republish the current local store.
wl sync
```

`wl sync` builds its push from the **remote tracking ref** after a successful
fetch and commits the local JSONL on top, so retargeting to any valid tip is
enough for the next sync to fast-forward.

**Safety.**

- Take a verified backup before any `update-ref` or object deletion.
- **Never** run `wl import` (it replaces the whole store) and never
  reinitialise `.worklog/worklog.db` — the SQLite store is the recovery source,
  not a casualty.
- After repairing the ref, `wl sync` republishes the authoritative local store,
  so reconcile item/comment counts (`wl status`) before and after to prove no
  data was lost.

## Held claims survive background syncs

Background syncs (`wl sync --if-idle` from herdr's auto-sync timer, auto-sync
spawns, `skill/shared/worklog_sync.py`) must never undo a claim. The invariant
is *actively worked ⇒ `status: in-progress`* (SA-0MTFTFUIH000UWM9); before
SA-0MVE34D9B005TUYJ a sync could write a pre-claim snapshot back over a held
claim — four times in one implement run (SA-0MVDQF3VW002PKCA) — forcing the
agent to re-claim between tool calls.

**What a sync now guarantees** (ContextHub `dev`, `src/claim-hold.ts`):

- An item that is `in-progress` — or carries a non-empty `assignee` while not
  `completed`/`deleted` — and was active within `syncClaimHoldTtlHours`
  (default 24 h; `0` disables) keeps its claimed `status`/`stage` pair when a
  sync pulls a stale row for it.
- The claim's `updatedAt`/`activityAt` are preserved: the losing stale row is
  not re-stamped as the newest row by `import()` / `upsertItems()` (that
  re-stamp is what made a reverted claim stick).
- Newer, *more active* transitions still win (`→ completed`, `→ in_review`, a
  close, an audit demotion of a completed item, a reassignment), attributed
  deletes still propagate, and a claim older than the TTL is released.
- Every refusal is recorded in the sync log (`~/.worklog/logs/sync.log`) and in
  `wl --json sync` output as `sync.claimHolds[]`.

**What agents should do:** nothing beyond the existing claim discipline —
`wl update <id> --status in_progress --assignee <agent>` when starting work.
If a claim *does* appear to revert, `wl --json sync` now names the store it
operated on (`sync.store`) and every refused downgrade, so the next recurrence
is diagnosable without source archaeology.

### Stale-claim reaper on the sync path

`skill/shared/worklog_sync.py` runs the TTL-bounded stale-claim reaper
(`skill/shared/claim_release.py::reap_stale_claims`) after a **successful**
sync (SA-0MW0F91KN004J06U AC3). It closes the "orphaned claim" window a
background sync cannot: a session killed with `SIGKILL` (or abandoned without
a supervisor) leaves its claim behind, and the sync path is the one place a
sweep is guaranteed to run without any herdr/ContextHub change.

- **TTL default 24 h**, configurable with `WORKLOG_CLAIM_REAPER_TTL_HOURS`
  (or `reap_stale_claims(ttl_hours=…)`).
- Only claims on **non-terminal** items older than the TTL are released
  (every non-empty assignee, including `Map`). The `needsProducerReview`
  **flag** is never cleared, and `completed`/`done`/`deleted` items are never
  touched; an item without a parseable claim timestamp (`claimedAt`) is never
  released blind.
- Each release is a `wl update --assignee ""` plus a worklog comment naming
  the previous assignee, so an automated cleanup is auditable and recoverable.
  The sweep is idempotent — a second pass finds nothing to release.
- The hook is **best-effort**: a reaper failure is logged and reported as
  `sync_worklog()["reaper"]` but can never downgrade the sync result.
  Disable it with `WORKLOG_CLAIM_REAPER=0` or
  `sync_worklog(reap_stale_claims=False)`.
- The committed post-pull hook (`.githooks/worklog-post-pull`) also runs the
  reaper after a successful Node `wl sync --if-idle` in the main checkout, so
  the sweep reaches the normal checkout/merge path too (SA-0MXQ494MI000JBS8).
  Every run appends one JSON line to `.worklog/logs/claim-reaper.log`; the
  hook stays silent on stderr and fail-open (bounded by
  `WORKLOG_REAPER_TIMEOUT`, default 120 s).

Full reference (ownership rule, TTL semantics, CLI):
[docs/dev/assignee-release.md](assignee-release.md).

## One store per repository (worktrees)

`.worklog/config.yaml` is tracked, so every implement/audit worktree under
`.worklog/worktrees/<name>` checks out a `.worklog/` directory that holds
configuration but **no store**. Two stores for one project prefix do not
serialise — the mutation lock (`worklog-data.jsonl.lock`) and the
`last-synced-ref` watermark are both derived from the data path — so they hold
different locks and watermarks while pushing to the same worklog ref.

`wl` therefore binds a command run inside a managed worktree to the **main
checkout's** store:

- a worktree `.worklog/` is used only when it is a genuine store (`wl init`
  wrote an `initialized` marker and/or `worklog.db`);
- otherwise the command binds to the main checkout's `.worklog/`;
- if neither exists the command fails with an actionable error naming
  `--worklog-dir` instead of silently creating a second store.

`wl --json sync` reports `sync.store.secondStore: true` (plus a warning in the
sync log) when it detects a second store, so the condition is visible rather
than silent.

**Agent rule (unchanged, now enforced):** when running `wl` from inside a
worktree, pass `--worklog-dir <main-checkout>/.worklog`
(`skill/shared/status_lifecycle.py` already resolves and injects it). See
[docs/dev/worktree-isolation.md](worktree-isolation.md).
