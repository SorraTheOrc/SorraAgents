# Worktree isolation for implementation work

All implementation work MUST happen inside the git worktree created by
`implement.py start <WIP-id>`. This document explains **why**, the one
non-obvious split agents hit (**`wl` needs the main checkout, edits need the
worktree**), and how to prove you are really inside the worktree — because
`cwd` alone does not confine an agent.

Related: [implement skill](../../skill/implement/SKILL.md),
[implement skill reference](implement-skill-reference.md),
[main-checkout wipe RCA](rca-main-checkout-wipe.md),
[test isolation](test-isolation.md). Origin: incident in repo
`tce-main-street` (epic `MS-0MUXW90YE009L4DQ`, child
`MS-0MUXWGT7G009THBO`), the 2026-10-26 ContextHub wipe
(`WL-0MVPADZ1Z000FOSG`, see
[the RCA](rca-main-checkout-wipe.md)) and work item `SA-0MUY9PSRS003V5CM`.

> **Normative invariant (WL-0MVPADZ1Z000FOSG).** A worktree-scoped agent run
> (build, test, finish, refactor) MUST NOT mutate the **main checkout** beyond
> the narrow allow-list in
> [The main checkout is a guarded surface](#the-main-checkout-is-a-guarded-surface).
> Every deviation is either refused before it happens or aborted loudly with
> the offending paths named — never carried silently into a commit or push.

## Repo-specific pages

This page is the framework-wide copy: `AGENTS_GLOBAL.md` links it by absolute
path and the implement skill points at it. ContextHub carries its own
[worktree-isolation page](/home/rgardler/projects/ContextHub/docs/dev/worktree-isolation.md)
with the guards that only apply inside that repository:

- **main-checkout deletions** — detecting, refusing and recovering from a run
  that removed files from the shared checkout;
- **repo-wide filesystem walks** racing concurrent worktree churn;
- **module resolution in a worktree** — `@worklog/shared` resolving into the
  main checkout's `packages/shared/dist`, and the stale-`dist` false red that
  follows from editing `packages/shared` in a worktree.

The rule in this page applies everywhere; read ContextHub's page as well when
the work item lives there.

## Why worktrees

`implement.py start` creates
`.worklog/worktrees/wl-<WIP-id>-<slug>` on a fresh branch forked from `dev`.
The worktree keeps each work item's edits off the shared checkout so that:

- concurrent agents never fight over the same working tree;
- `implement.py finish` can build, test, commit and push exactly the changes
  for one work item;
- a failed or abandoned run can be discarded without touching `dev`.

`implement.py finish` refuses (fails closed) when it detects changes outside
its worktree, and `phase_parent`/`drive` detect a driven child whose work
landed outside its worktree — in the main checkout **or another item's linked
worktree** — see **The placement guard** below.

## The split: `wl` reads the main checkout, edits live in the worktree

`wl` stores work-item data in `<main-checkout>/.worklog/` — **not** in the
worktree. A linked worktree has no local `.worklog`, so:

- running `wl sync` (or any `wl` command) from inside a worktree fails or
  operates on the wrong store;
- the temptation is to stop prefixing commands with the worktree path and
  instead `cd <main-checkout> && ...` — **this is the incident**. Once you are
  in the main checkout it is very easy to write files there too.

The rule is simple: **edits stay in the worktree; `wl` targets the main
checkout's `.worklog` explicitly.** You never need to leave the worktree to
run `wl`.

### Correct: run `wl` from inside the worktree

Pass the main checkout's worklog directory explicitly with `--worklog-dir`:

```bash
# From inside .worklog/worktrees/wl-<WIP-id>-<slug>:
wl --worklog-dir /abs/path/to/main-checkout/.worklog \
   comment add <WIP-id> --comment "..." --author "<agent>" --json

wl --worklog-dir /abs/path/to/main-checkout/.worklog \
   show <WIP-id> --json
```

`StatusLifecycle` resolves the same directory automatically (its
`--worklog-dir` precedence: explicit > prefix-to-sibling scan > cwd chain),
so workflow scripts that use it keep working from a worktree. The cwd-chain
resolution accepts **initialised** `.worklog` directories only and never
builds a nested `.worklog/.worklog`: an ancestor already named `.worklog` is
its own candidate, so a cwd inside `<main>/.worklog/worktrees/wl-<id>-<slug>`
resolves the main checkout's initialised store — never a worktree's
committed `config.yaml`-only copy or a stale `<main>/.worklog/.worklog`
(SA-0MW0JHMJE006GWQB).

### Wrong: leave the worktree to run `wl`, then edit there

```bash
# DO NOT DO THIS — it is how work lands in the main checkout:
cd /abs/path/to/main-checkout && wl show <WIP-id> --json   # forgets to return
# ...now every subsequent edit path is under the main checkout...
```

## Verify the worktree root before your first edit

`cwd` is only a hint — an agent can override it per command by prefixing
`cd <main-checkout> && ...`. Before the first write, assert the root and keep
every write/edit path inside it.

```bash
# 1. From inside the worktree, confirm the git root is the worktree:
expected="/abs/path/to/main-checkout/.worklog/worktrees/wl-<WIP-id>-<slug>"
test "$(git rev-parse --show-toplevel)" = "$expected" \
  || { echo "REFUSING: not in $expected"; exit 1; }
```

A driven child session is additionally given the root in the environment, so
it can assert without hard-coding a path:

```bash
test "$(git rev-parse --show-toplevel)" = "$IMPLEMENT_WORKTREE_PATH" \
  || { echo "REFUSING: outside the driven worktree"; exit 1; }
```

Rules:

- Never edit through an absolute path under the main checkout (for example
  `/abs/path/to/main-checkout/src/...`) — that writes outside the worktree
  even when the shell `cwd` looks correct.
- Never `cd` into (or write through) **another item's linked worktree** —
  `.worklog/worktrees/wl-<other-id>-*` — a sibling worktree belongs to that
  item's session; `phase_parent`/`drive`/`finish` detect a child that writes
  there and fail closed naming both roots (SA-0MW5FIJNQ002Z24I).
- Resolve every `write`/`edit` target inside the worktree root.
- If you `cd` anywhere, `cd` back before editing; prefer a single explicit
  `--worklog-dir` invocation over changing directory at all.

## `IMPLEMENT_WORKTREE_PATH`

`phase_drive` exports `IMPLEMENT_WORKTREE_PATH` (the absolute child worktree
path) into each driven child session's environment, alongside the
`IMPLEMENT_DRIVE_ACTIVE=1` recursion guard. It is the machine-checkable
counterpart to the human instruction above — and it is **enforced**, not
advisory (SA-0MX0G26S4001V4VR). For a cross-repo item the declared worktree
lives under the delivering checkout named by its `## Code Root` declaration,
never under the worklog checkout — see
[Cross-repo items: the code root declaration](#cross-repo-items-the-code-root-declaration).

### The chokepoint

Every `implement.py` subcommand passes through one guard in `_main`, **before
any phase runs** and therefore before the first mutation
(`_enforce_driven_confinement` → `_confinement_verdict`). A driven child whose
effective repository root is **not** its declared worktree is refused, and the
message names the declared worktree, the offending root and the recovery rule:

- the **main checkout** — the shared surface every other session's `finish`
  scans;
- a **sibling item's linked worktree** — that tree belongs to its own session,
  and racing it is forbidden;
- an **unrelated repository**, or a path outside any git work tree.

**Declared submodules of the declared worktree are allowed.** A deliverable
that lives inside a submodule checked out *inside* the declared worktree (for
example `<worktree>/core/scripts/vitest-run-with-retry.ts`) has the submodule
root as its nearest git toplevel, not the worktree root. The single rule
therefore allows a path when **either** its nearest toplevel is the declared
worktree, **or** it lies under `<worktree>/<declared-submodule-path>` for a
submodule declared in the **worktree's own** `.gitmodules`
(`shared.worktree_deps.iter_declared_submodule_paths`) and that inner root is a
real submodule checkout — its git dir resolves inside the worktree's git dir
(`<main>/.git/worktrees/<wt>/modules/<path>`). The allowance fails closed: an
undeclared nested checkout that merely happens to live inside the worktree, a
missing or unreadable `.gitmodules`, and an inner git dir outside the
worktree's git dir are all refused. The verdict records the enclosing declared
submodule path in `submodule_path` (null when none matched).

A non-driven session (`IMPLEMENT_WORKTREE_PATH` unset) is a pass-through: the
policy applies to driven children only. An **unusable** declaration — empty,
relative, missing, or not a linked worktree — fails **closed** with an
actionable message; a silently ignored declaration is exactly the defect this
guard removes.

### `confinement-check` (JSON policy query)

```bash
python3 skill/implement/scripts/implement.py confinement-check [--path <target>]
# {"allowed": true|false, "worktree": "<declared root>", "code_root": "<IMPLEMENT_CODE_ROOT or null>",
#  "cwd": "<classified path>", "checkout_root": "<git root containing it>",
#  "repo_root": "<true main checkout root, derived from the declared worktree>",
#  "submodule_path": "<enclosing declared submodule path or null>", "reason": "<why>"}
```

`repo_root` is the main checkout root derived from the declared worktree
(`_get_repo_root(declared)`), never from the path's nearest toplevel — so a
refusal of a main-checkout submodule is not mislabelled as "the main
checkout". `submodule_path` names the enclosing declared submodule
(repository-relative, e.g. `core`) when the path lies under one, whether the
submodule rule accepted it or a fail-closed check refused it; it is `null`
otherwise.

It always prints JSON and exits non-zero when the resolved path is outside the
declared worktree. `--path` defaults to the current directory; a
**not-yet-created** target (the pre-edit extension's use case) resolves through
its nearest existing ancestor, so a write can be judged before it happens.

`phase_start` invoked from inside a linked worktree records the verdict as
`report["confinement"]` (`declared_root`, `actual_root`, `allowed`, `reason`)
alongside the preserved `main_checkout_pre_check`
(`{"verdict": "skipped", "reason": "inside a linked worktree"}`).

### Pre-edit confinement (the extension)

A stray `write`/`edit` never passes through `implement.py`, so the chokepoint
above cannot stop it — only the after-the-fact placement scan notices, by which
point the shared checkout is dirty. Driven children therefore load a bundled Pi
extension with an explicit `-e <path>` (which `--no-extensions` does not
disable):

- `skill/implement/extensions/worktree_confinement.ts` — the Pi entry point:
  one `tool_call` handler, `isToolCallEventType` for `write`/`edit`.
- `skill/implement/extensions/worktree_confinement.js` — the judgement, with no
  Pi imports (the same split as `pi-client/proxy-sse-signals`, so the plain
  Node harness can drive it).

It holds no path policy of its own: the target is normalised the way the
built-in tools resolve it (relative paths against the session cwd, `~`, `@`
and `file://` inputs) and the verdict comes from
`implement.py confinement-check --path <target>`, so the rule is implemented
and tested once, in Python. Fail modes are deliberate:

| State | Behaviour |
|---|---|
| `IMPLEMENT_WORKTREE_PATH` unset | no-op; the checker is never spawned |
| allowed target | no block |
| refused target (main checkout, sibling worktree, unrelated repo, outside any work tree, undeclared nested checkout) | block, naming the declared worktree **and** the refused path |
| set but unusable, or the checker cannot run | **block** (fail closed) |
| `bash` tool call | not inspected — a shell redirect cannot be classified; the placement scan and finish gate are the backstop |

**Recovery:** a refused driven child re-targets the edit inside its own
worktree (`$IMPLEMENT_WORKTREE_PATH`) and continues. It must not retry the
write against the main checkout, and must not stash, commit or revert files it
did not author.

Both spawners pass the extension (`_default_session_spawner` and
`_pane_session_spawner`) and report its resolved path as
`confinement_extension`; `phase_drive` copies that into the child's
`children_driven` entry. The path is resolved from `implement.py` itself, so
the installed `~/.pi/agent/skills/implement` symlink works. Tests:
`skill/implement/tests/test_worktree_confinement_extension.py` (Node harness
over a stub `confinement-check`, skipped when `node` is absent).

### Store resolution for a driven child

A child's worktree lives in the **host** repository, but its work item may be
owned by a *different* project's store (e.g. a `WL-` item driven from a
SorraAgents worktree). A plain `wl` call inside the worktree would resolve the
host repository's repo-tracked `.worklog/config.yaml` and report the child's
own item as missing — or silently create a throwaway
`worktree/.worklog/worklog.db`.

`phase_drive` therefore calls `_child_session_env(..., work_item_id=child_id)`
which resolves that **specific child's** store through the shared
`resolve_worklog_dir(child_id)` (prefix-to-sibling scan, then cwd fallback)
and exports it as `WL_WORKLOG_DIR`. The variable is exported unconditionally
whenever a store resolves — including for a same-prefix (`SA-`) child, whose
resolved store is the repository default — so the child environment is a pure
function of the resolved store. When no store resolves, the variable is
omitted (and any inherited value dropped) with a warning, so the child
degrades to cwd-based resolution. The variable is on the pane allow-list, so
both drive transports deliver it.

`wl` honours the store with the precedence **flag > env > cwd**: the
`--worklog-dir` flag always wins, then `WL_WORKLOG_DIR`, then cwd-based
resolution. The variable scopes store *resolution* only — `wl sync` keeps its
main-checkout-only refusal (a foreign worktree cannot sync) and no second
store is created inside a managed worktree.

The `wl` side of that contract lives in the **ContextHub** repository
(`src/worklog-paths.ts` and `src/cli-main.ts`), shipped in `wl` 1.5.1 and
tracked as WL-0MXNREW6F0059ZB0; there are no `wl` sources in this checkout.
The SorraAgents side (pointer export plus the end-to-end evidence in
`skill/implement/tests/test_drive_child_session.py::TestDrivenChildStoreResolutionEndToEnd`)
exercises the installed CLI with a real sibling store: the foreign child
claims, reads, comments and finishes in its own store (AC1), the same-prefix
child keeps the repository store (AC2), flag > env > cwd holds (AC3), and
`wl sync` from the foreign worktree stays refused with no throwaway database
(AC5). Those tests skip when the installed `wl` predates 1.5.1 (the
`WL_WORKLOG_DIR` fallback), so an older CLI cannot yield a false pass.

The pointer is **session-scoped**: the child session keeps `WL_WORKLOG_DIR` so
its `wl` calls resolve the owning store, but the test subprocesses the child's
dev-push full-suite gate spawns do **not** inherit it. `wl` honours the pointer
over cwd-based discovery, so an inherited value redirected fresh-repo/temp-project
fixtures (e.g. `skill/intake/tests/test_intake_fresh_repo_e2e.py`, the shared
group's temp-project tests) at the host project's store and false-reddened the
gate (SA-0MXPLVKQA000GLNA). The runner's single suite-command env builder
(`test_runner.subprocess_env_with_scrubbed_overrides`, used by
`run_tests._suite_command_env`) therefore scrubs `WL_WORKLOG_DIR` via
`shared.store_pointer_env.scrub_store_pointers()` — the scrub applies only to
the test subprocess environment, never to the driven child session itself.

## Cross-repo items: the code root declaration

An item can be **tracked** in one repository's worklog and **delivered** in
another checkout — the `WL-` item tracked in ContextHub whose Key Files live
in the SorraAgents checkout is the worked example. `implement.py start`,
`parent` and `drive` resolve the item's delivery repository **before**
creating a worktree or branch or spawning a session, so the tree is created
under the checkout that holds the item's Key Files rather than under the
worklog checkout.

### Declaring the code root

The delivery checkout is declared in the work item description as one
absolute path in a `## Code Root` section (the bold `**Code Root:**` form is
also accepted), following the `## Key Files` precedent:

```markdown
## Code Root

/home/rgardler/projects/SorraAgents
```

The section holds **one absolute path**. It is parsed by the single shared
reader `skill/shared/code_root.py`; the intake/plan writer and validator are
documented in the
[interview skill reference](interview-skill-reference.md#code-root-declaration-cross-repo-items).
A declared value that is empty, names multiple paths, is relative, does not
exist, or is not a git working-tree root is rejected with a named reason —
never silently ignored and never downgraded to the worklog checkout.

### Resolution precedence

The precedence is exactly `--code-root <path>` flag > `IMPLEMENT_CODE_ROOT` >
the item's `## Code Root` declaration > the worklog checkout. An empty value
falls through to the next rung; a non-empty unusable value is rejected. The
code root is **never auto-derived** (no sibling-checkout scan and no
Key-Files guessing to pick a repository); automatic derivation is tracked by
`WL-0MXWTXN3P0021E6S`.

### What is created where

- **Worktree:** `<code-root>/.worklog/worktrees/wl-<id>-<slug>` — created in
the delivering checkout, on a fresh branch cut from that checkout's `dev`.
- **State file:** `<worktree>/.implement_state.json` records the delivering
repository's main checkout as `repo_root` (for an in-repo item that is the
worklog checkout; see [the state-file contract](#the-state-file-repo_root-is-the-main-checkout)).
- **Driven child propagation:** `IMPLEMENT_WORKTREE_PATH` points at the
tree under the code root, and `IMPLEMENT_CODE_ROOT` carries the resolved root
alongside `--code-root` in the child's argv, so descendant phases and
`confinement-check` resolve the same checkout without re-parsing the
declaration. `WL_WORKLOG_DIR` still carries the child's own worklog store.

### Worked example: `WL-` item tracked in ContextHub, delivered in SorraAgents

Work item `WL-0MXN4WVSB008M42R` is tracked in ContextHub but its Key Files
live in `/home/rgardler/projects/SorraAgents` and it declares:

```markdown
## Code Root

/home/rgardler/projects/SorraAgents
```

Start it with the declaration (the fixed runtime resolves it from any cwd;
until installed, start from the delivering checkout), or with the explicit
`--code-root` override:

```bash
cd /home/rgardler/projects/SorraAgents
python3 skill/implement/scripts/implement.py start WL-0MXN4WVSB008M42R

# Explicit override for this run only:
python3 skill/implement/scripts/implement.py start WL-0MXN4WVSB008M42R \
  --code-root /home/rgardler/projects/SorraAgents
```

The same `--code-root` option is accepted by `parent` and `drive` and applies
to every child they resolve (each child's own `## Code Root` declaration wins
over the fallback when no flag or env override is given).

### Refusal verdict and remedy

When the delivery repository cannot be resolved, the run is refused **before
any worktree, branch or child session is created**; the claim is released and
the item is left `open`. The report carries `success: false` and a
machine-readable `cross_repo_refusal` verdict whose `reason` is one of:

| `cross_repo_refusal.reason` | Meaning |
|---|---|
| `empty_declaration` | the `## Code Root` section is empty |
| `multiple_paths` | the section names more than one path |
| `relative_path` | the declared path is not absolute |
| `path_not_found` | the declared path does not exist |
| `not_a_git_root` | the path is not a git working-tree root |
| `key_files_absent_from_worklog_checkout` | no declaration and none of the item's `## Key Files` exist in the worklog checkout |
| `unresolved_code_root` | fallback when the reader supplies no specific reason |

The message names the item id, the declared (or absent) value, the missing Key
Files and the exact remedy:

> Cross-repo refusal for `<id>`: cannot resolve the delivery repository
> (reason=`<reason>`). Declared code root: `<declared>`. Key Files absent from
> the worklog checkout `<worklog checkout>`: `<missing>`. Remedy: declare the
> delivering checkout in the work item's `## Code Root` section, or pass
> `--code-root <path>` (or set IMPLEMENT_CODE_ROOT) to the absolute path of
> the git working-tree root that holds the item's Key Files, then re-run.

Apply the remedy:

```bash
# add the declaration to the item description, then re-run:
python3 skill/implement/scripts/implement.py start <id>

# or override without editing the description:
python3 skill/implement/scripts/implement.py start <id> \
  --code-root /abs/path/to/delivering/checkout

# or via the environment (same effect):
IMPLEMENT_CODE_ROOT=/abs/path/to/delivering/checkout \
  python3 skill/implement/scripts/implement.py start <id>
```

The full resolution steps, report shape and propagation details are in the
[implement skill reference](implement-skill-reference.md#cross-repo-delivery-checkout-and-code-root-resolution).

### Bootstrap note

Until the code-root fix is released and installed (re-run
`scripts/install_pi.sh` to refresh the runtime skill copy), an older runtime
derives the worktree from the checkout it is launched in. Start a cross-repo
item **from the delivering checkout** (for example
`cd /home/rgardler/projects/SorraAgents` before running `implement.py start`)
so the worktree lands in the repository that holds its Key Files.

## The state file: `repo_root` is the main checkout

`<worktree>/.implement_state.json` records the run's metadata. Its
`repo_root` field has exactly one meaning: **the delivering repository's main
checkout root** — never the worktree, never a path inside it. For an in-repo
item the delivering repository is the worklog checkout; for a cross-repo item
it is the resolved code root named by `## Code Root`, never the worklog
checkout.

This matters because every consumer of that field acts on the delivering
repository's main checkout:

- `finish` fast-forwards `dev` in the main checkout (hygiene only) and posts
  the parent-branch sync there;
- the **dev push runs from the worktree** that holds the pushed commit — not
  from `repo_root` — so `.githooks/pre-push` resolves its project root to the
  pushed tree and validates the pushed commit (SA-0MVTFMB7K002Y1F3); a
  pre-push subject guard refuses the push (naming the commit, branch, worktree
  and actual `HEAD`) when the worktree does not hold that commit or has tracked
  uncommitted changes that a recovery rebase cannot carry;
- the pre-push gate's **subject is the pushed commit**
  (SA-0MVTRBT50005DUEH): the hook forwards `<local_sha>` as
  `run_tests.py --gate-commit`, which measures (and cache-keys against) a
  checkout of that commit with no dirty paths — the pusher's worktree on the
  normal finish path, else another clean `git worktree list` checkout — and
  refuses the push when none exists. A push from a **dirty** linked worktree
  therefore cannot leave a green verdict behind: either another clean worktree
  of the commit is gated, or the push is refused;
- `_remove_worktree(..., repo_root=<value>)` refuses to remove a path that
  resolves to `repo_root`, so a worktree recorded as the root makes finish
  raise `REFUSE to remove the repository root` *after* a successful push;
- the signal handler restores (`git checkout` / `git pull`) in `repo_root`.

**Resolution rule.** `phase_start` resolves it with `_get_repo_root()`, which
returns the main checkout even when invoked from **inside** a linked worktree
(`git rev-parse --git-common-dir`'s parent). Resuming `start` from inside an
existing worktree — the normal driven-child pattern — therefore also records
the main checkout. Never derive it from `Path.cwd()`: when `cwd` is the
worktree that writes the worktree into the state file.

**Stale state is repaired, not trusted.** A state file written by an older
build may already carry the worktree (or a path inside it) as `repo_root`.
`finish` and `abort` detect that (`_resolve_main_repo_root`), log the rejected
and the derived value at WARNING, and use the main checkout root anyway — so a
stranded worktree finishes cleanly without hand-edited JSON.
`_remove_worktree`'s safety gates are unchanged: the corrected root is
supplied to them, the gates are never relaxed.

Regression coverage (real temp git repo plus linked worktree, no
`_get_repo_root` mocking): `skill/implement/tests/test_repo_root_resolution.py`.

**Worktree-path resolution rule.** The default worktree path returned by
`worktree_path_for()` is **relative to the main checkout**
(`.worklog/worktrees/wl-<id>-<slug>`), not to `cwd`. `phase_start` resolves it
by joining it onto the main checkout root (`_get_repo_root()`, preserving the
historical `cwd` fallback when that returns `None`) — never with
`Path(wt_path).resolve()`. Resolving a relative path against `cwd` when `cwd`
is the item's own linked worktree nests it as
`<worktree>/.worklog/worktrees/wl-<id>-<slug>`: `_is_worktree()` then misses the
registered tree and `git worktree add` attempts a nested creation that fails,
breaking the driven-child / post-crash resume (SA-0MVXUGXS5006M3HF).
`--worktree-path` keeps its historical semantics: an absolute override is used
as given, a relative override resolves against `cwd`.

Regression coverage (real temp git repo plus linked worktree, no
`_get_repo_root` mocking):
`skill/implement/tests/test_phase_start_resume_from_worktree.py`
(SA-0MVXUGXS5006M3HF).

**Discovery ownership rule.** `_discover_worktree` follows the same single
ownership rule: `.implement_state.json`'s `work_item_id` is the authoritative
record of which item owns a tree — a `cwd` candidate is accepted only when its
state file records the requested item, and the otherwise main-root-anchored
`wl-<id>-*` scan prefers the state-file holder, else the lexicographically
first match, rather than guessing. Full contract:
[implement-skill-reference.md](implement-skill-reference.md#worktree-discovery-ownership-sa-0mx3dnvaq0094jcb).

## Worktree removal ownership

A worktree must never be deleted out from under the session that owns it as
its cwd: doing so makes every later `bash` call fail with `Working directory
does not exist` (absolute-path file tools keep working), exactly when the
session still has to render its end-of-session report (SA-0MVTE8XAJ002IUDR).
The completion comment and the read-only post-push verification are no longer
session steps: they run inside `finish`, before the terminal write
(SA-0MVXUSK02003ZMDN). Exactly one owner removes a worktree, decided by
context:

| Flow | Owner | When |
|---|---|---|
| Driven child session (`IMPLEMENT_DRIVE_ACTIVE=1`) | `implement.py drive` | After the child's session exits; terminal child, clean tree only |
| Opted-in plain leaf (`finish --keep-worktree` / `IMPLEMENT_KEEP_WORKTREE=1`) | The session itself (or an operator) | The session's **last** bash command, after the report (the comment and verification already ran inside `finish`, SA-0MVXUSK02003ZMDN) |
| Plain leaf (default) | `finish` | Immediately after a successful dev push |
| Parent/parent-phase flow | `phase_parent` (its own `finish` subprocess per child) | Each child is finished in its own subprocess and its worktree removed there — no session-level cleanup instruction applies |
| Aborted item | `abort` | Unconditionally |

`_should_defer_worktree_removal()` is the single deferral predicate
(`IMPLEMENT_DRIVE_ACTIVE`, `--keep-worktree`, `IMPLEMENT_KEEP_WORKTREE`); it
gates `finish`'s Step 6b/7 so the tree, its branch and
`.implement_state.json` survive a deferred finish, and it is honoured by the
signal handler (`SIGTERM`/`SIGINT` still releases the item, never the tree).
Removal itself stays `cleanup_worktree_processes` + `_remove_worktree` (plus
`remove_state`) — no second deletion mechanism.

**Interruption safety.** A deferred finish leaves the tree present and
reported, never half-removed: `phase_start` resumes onto the retained
worktree instead of failing on `git worktree add`, and the driver's
start-of-run sweep (terminal children only) plus its `retained_worktrees`
report (each with a `git worktree remove … && git worktree prune` remedy) keep
a deferred tree from leaking. A plain leaf session that deferred its own
removal finishes the job with
`python3 skill/implement/scripts/implement.py cleanup <work-item-id>` as its
**last** bash command — the command `finish` names in its completion comment,
human output and JSON report (`steps.worktree_cleanup.command`). The action
shares the driver's single removal path, refuses a non-terminal item and a
dirty tree, and is an idempotent reported no-op for an already-absent tree.
Full contract:
[implement-skill-reference.md](implement-skill-reference.md#worktree-removal-ownership-sa-0mvte8xaj002iudr).

**The session-side removal is `implement.py cleanup <id>`**, not a raw `git
worktree remove` (SA-0MVTHIZE0007EAKZ): it routes through the same
`cleanup_worktree_processes` → `_remove_worktree` → `remove_state` path, so it
inherits the dirty-tree, repo-root and not-a-worktree refusals, and it refuses
to touch a non-terminal item. It must be the session's **last** bash command,
and re-running it is a reported no-op (`already_absent`) — see
[session-side removal
action](implement-skill-reference.md#the-session-side-removal-action-implementpy-cleanup-id).

## A branch upstream that points at itself breaks `git pull`

A linked worktree and the main checkout **share** `.git/config`, so the
branch-level tracking keys are **one per branch name**, not one per checkout:
`branch.<name>.remote` and `branch.<name>.merge` written from any worktree
are the same keys every other checkout (and every future `git pull`) reads.

`.` is the legitimate **worktree-ownership signal**. `git worktree add --track
-b wl-<id>-<slug> <path> dev` records `branch.wl-<id>-<slug>.remote = "."`, and
that value deliberately **survives `git worktree remove`** — sandbox cleanup
relies on it. For a `wl-*` branch it is correct and expected.

On a **long-lived** branch (`dev`, `main`, and any branch named in the
repository's release config) the identical value is a defect: `git pull`
resolves the upstream to the *same repository*, prints `From .` /
`Already up to date`, exits 0, and no remote data ever arrives. The failure is
silent, so agents keep running stale skills and a stale worklog view while
believing they are up to date (SA-0MVX1M6HH004YPX2).

Two supported operations write the key:

```bash
# 1. Worktree registration tracking a LOCAL base branch (implement.py start)
#    — correct: only the NEW wl-* branch gets "."; dev/main keep origin.
git worktree add --track -b wl-<id>-<slug> <path> dev

# 2. A push whose remote is the local path form — DEFECT on a long-lived branch:
git push -u . dev:dev      # → branch.dev.remote = "."
```

### Detect

| Surface | Behaviour |
|---|---|
| `scripts/hygiene_check.sh` (check 6) | reports every self-referential long-lived branch as a **warning** (exit 1); `--json` line `{"check":"self_referential_upstream","status":"warning","defects":[…]}` |
| `implement.py start` | emits the same finding as a **warning** at the start of every run (`steps.self_referential_upstream` in the JSON report) |

The detection module is `skill/shared/self_referential_upstream.py`
(`detect_self_referential_upstreams(repo)`; findings carry `branch`, `type`
(`defect`/`expected`), `remote`, `merge`, `message`). `wl-*` branches are
classified `expected` and are never defects. Directly:

```bash
python3 skill/shared/self_referential_upstream.py --json   # exit 1 if defects
```

Both integrations are **fail-open**: they never block a work item, never
rewrite configuration, and degrade to a skip when the module or the
repository is unavailable.

### Repair

Repair is an explicit operator action — nothing rewrites the config
implicitly:

```bash
# Preview first (writes nothing):
python3 skill/shared/self_referential_upstream.py --fix --dry-run --json
# Repair: only when "origin" is a configured remote AND it has the branch
python3 skill/shared/self_referential_upstream.py --fix --json
# Equivalent manual repair for one branch:
git branch --set-upstream-to=origin/dev dev
```

`--fix` writes only `branch.<name>.remote = origin` and
`branch.<name>.merge = refs/heads/<name>`; it refuses when `origin` is missing
or does not advertise the branch, never touches a `wl-*` branch, and never
checks out or modifies a working tree. Exit codes: `0` no defects left, `1`
defects remain, `2` environment error (no repository / no `origin` remote).

### Verify

```bash
git config --get branch.dev.remote        # must print: origin (never ".")
git pull                                  # must show "From github.com:…", not "From ."
git log origin/dev..dev                   # must be empty after the pull
```

### Prevention

No framework code path can produce the defect any more
(SA-0MVX35ABT000I1PD): `implement.py start` keeps `--track` for the `wl-*`
branch (the ownership signal stays) but **asserts** — after registering the
worktree, and again on every run — that the **parent** branch's tracking
config is untouched, failing loudly if a registration ever writes `remote=.
` onto the parent branch name; and every framework `git push` uses the
configured remote **name** (`origin`), never a path or `.` form, so `-u` can
never record a self-upstream.

## The placement guard

`phase_parent`/`phase_drive` fail closed when a **non-terminal** child has
written outside its own worktree. The tightened rule (parent
SA-0MWRCSJK8000H9HA) is that **non-excluded main-checkout dirt is a violation
even when the child's worktree also holds work** — dirty files *or* commits
ahead of the parent HEAD (`dev`), however far *behind* the worktree is. That
is the 2026-11-22 incident shape: an abandoned main-checkout edit plus a
committed slice in the worktree. The worktree's own state no longer exempts
the main checkout; it decides only *which* message is produced (one when the
worktree holds work, one when it holds none).

A **registered sibling worktree** of the same repository is the second
surface (another item's linked tree, which the stray child wrote into instead
of its own). The sibling branch keeps its original exemption: a dirty sibling
is not evidence while the child's own worktree holds work, because sibling
trees are legitimately mid-session dirty for other live items.

The failure names the offending surface(s) — the main-checkout paths, or the
sibling root with both roots and the offending sibling paths — does **not**
advance the parent (SA-0MW5FIJNQ002Z24I), and tells the agent to move the edit
into the worktree. A fail-closed refusal mutates neither item's status: it
reports (comment + structured `placement_violation` fields) and stops the
chain.

### Preserved exemptions

The tightened rule exempts only dirt that is genuinely not the child's. Each
class below is pinned by a test and must survive any future tightening:

| Exemption | Why it is not evidence |
|---|---|
| **Clean main checkout** | there is no foreign change surface at all |
| **`.worklog/`-only dirt** | the worklog store's own bookkeeping, never source: `_classify_child_worktree` / `_has_worktree_changes` stay clean |
| **Declared `ignoreDirtyPaths`** (per surface, `.pi/skills_extensions/implement/extension.json`) | read-only background state the project explicitly declares; additive, so undeclared dirt in the same tree still counts |
| **Submodule noise** (e.g. the `core/node_modules` link farm) | a dirty gitlink whose only inner changes are expected-dirty paths is not a surface; a genuine inner edit still fails closed |
| **Spawn-failure evidence** (`<worktree>/.worklog/spawn-failure.json`) | the session died before writing, so the dirt pre-dates it; the child is reported startable again (SA-0MWGZ8NWP009QD8G) |
| **Behind-only worktree** (no dirty files, no commits ahead, however far behind) | still "no work" on the child's side; the ahead-count, not a HEAD comparison, keeps a long-running drive correct (SA-0MVRN5Q67005H3M5) |
| **Sibling-surface exemption** | a dirty sibling is not evidence while the child's own worktree holds work; only a sibling holding the work *instead of* an empty child worktree triggers the sibling branch |
| **Foreign-worktree churn** | a sibling whose post-baseline churn proves *another* git session produced it — every commit it gained is subject-tagged with the sibling's **own** work-item id (`<SIBLING-ID>: …`, resolved from the worktree directory name via `_worktree_path_to_item_id`), or it is mid-rebase/merge/cherry-pick/revert — is not this child's write, with or without a live child lock (AH-0MXSU0QKW0040NWP, SA-0MXNMJ8HI003QFE9). A commit tagged for a third item, untagged, or tagged for this child stays reportable and the violation names it |

Pre-existing **ambient** dirt is a time-based exemption on top of these: the
session baseline (below) exempts what was already dirty before the child's
session, while a baseline-less run reports every non-excluded path (fail
closed).

**Spawn-failure evidence** is the one exemption with a moving capture point:
`phase_drive` records the failure in `<worktree>/.worklog/spawn-failure.json`
so the foreign dirt is pre-existing and unrelated and the child is reported
startable again (the next `drive` re-spawns it). The record is written on the
budget-exhausted failure **and** immediately before an
`infrastructure`-classified child is re-spawned on the retry budget, so the
exemption applies from the moment of that classification: a transient provider
failure never lets the re-run parent phase attribute a live sibling worktree's
mid-flight work to the failed child (WL-0MWWBJJBD008TBPB).

A **foreign repository checkout** — even one reachable by path — is never a
sibling: only paths `git worktree list` registers for the child's own
repository count (cross-checkout attribution).

The guard only counts **live foreign surfaces**. A dirty sibling is evidence
only when it could belong to a live session, so two classes are filtered out
(`_is_live_foreign_surface`, WL-0MWQLHDOS006CAIH): a tree **outside** the
repository's worktree root (`.worklog/worktrees/` — `/tmp` scratch trees,
ad-hoc manual checks) when the child's own worktree lives inside that root,
and a tree whose **owning work item is terminal** (`completed`, `in_review`,
`done`, `deleted`), wherever it lives. Stale debris therefore never refuses a
clean child again, while a child that really wrote into another **live** item's
worktree still fails closed with the same message (the sibling root and its
paths). Ownership is read from the worktree directory name (`wl-<ID>-<slug>`,
`audit-exec-<ID>`) and resolved with one `wl show` per *dirty* sibling — the
fast paths (the child's own worktree holds the work; no dirty siblings) never
spawn one. Unresolvable ownership — an untagged directory name, `wl`
unavailable, or an id that does not resolve — stays **fail-closed**, and every
skipped surface is reported by one informational log line so an operator can
see why a previously-blocking tree no longer blocks. Nothing is ever pruned
here: the tree is still the operator's to remove (see
[the prune remedy](#stale-worktree-debris-the-prune-remedy)).

A **third** class is filtered for concurrent drives: a sibling whose owning
item holds a **live `child-<id>.lock` from a different session** is being
written by that session, not by the child under check — see
[concurrent drives in one checkout](implement-skill-reference.md#concurrent-drives-in-one-checkout-ms-0mx65pzjn008s1bm).
No lock, a stale lock or a lock held by this very session keeps the surface
reportable, so genuine stray writes remain fail-closed. Two `implement.py
drive` runs can therefore share one checkout without aborting each other's
children with a false-positive placement violation
(MS-0MX65PZJN008S1BM).

A **fourth** class is filtered by *evidence* rather than a lock: a sibling
whose post-baseline churn carries proof that another git session produced it —
every commit it gained since the baseline is subject-tagged with the sibling's
**own** work-item id (the id its worktree directory names, resolved through
`_worktree_path_to_item_id`), or the sibling is
mid-rebase/merge/cherry-pick/revert (a marker a file-write stray can never
create, which also discounts the commit gain). The evidence filter lives in
`_sibling_attribution_evidence`, is reached only through the single attribution
seam `_attributable_foreign_paths`, and applies **only** with a session
baseline — the legacy no-baseline guard, unresolved ownership, untagged commit
subjects, commits tagged for a *third* work item and commits tagged for this
child all stay fail-closed, and the violation names the gained commits that
carry no evidence. A sibling's own item committing or rebasing there during the
child's session therefore never loses the child's work — including when that
session has already released its child lock at scan time
(AH-0MXSU0QKW0040NWP, SA-0MXNMJ8HI003QFE9). A reset-to-dev recovery
clears the stale `<worktree>/.worklog/session-baseline.json`
(`_reset_child_worktree`) and the drive records a fresh ambient one
(`_refresh_session_baseline_after_reset`), so the very next parent-phase scan
is never compared against a pre-reset baseline. Regression pins:
`skill/implement/tests/test_drive_sibling_worktree_stray.py::test_concurrent_rebase_conflict_in_the_sibling_is_not_attributed`,
`skill/implement/tests/test_drive_sibling_worktree_stray.py::test_the_siblings_own_commit_is_not_an_offender_without_a_lock`
and
`tests/test_implement_drive_recovery.py::test_drive_recovery_records_a_fresh_ambient_baseline`.

### The `cwd`/sibling asymmetry

The finish-phase gate (`_worktree_placement_violation`) is cwd-sensitive in
one direction only. `cwd` never short-circuits the guard: the main-checkout
scan runs for **every** cwd, including the normal driven-child shape where
`cwd` is the child's worktree — a child can write through an absolute path
under the main checkout while its `cwd` looks correct. `cwd` only resolves
*which* surface a **sibling** check targets: when it sits inside a registered
sibling worktree, that sibling is checked as its own write surface (own
worktree with no work + dirty sibling ⇒ refusal naming both roots) and the
same live-surface filter applies, after the child's own worktree and the
sibling's dirt have been checked.

### Recovery

A refusal names every offending path and both roots where they differ. Clear
it without touching another session's work:

- **Move the edit into the worktree** — copy the named paths in, then restore
  the main checkout (`git -C <main> checkout -- <path>` for a tracked path,
  or remove the untracked path). Re-run `implement.py finish` from the
  worktree.
- **Commit or stash it in the main checkout** — acceptable only for your own
  work and only with operator permission; a committed or stashed path is no
  longer uncommitted dirt, so the gate clears. Never stash, commit or revert
  another session's changes (see [Recovery: the main checkout was
  mutated](#recovery-the-main-checkout-was-mutated)).
- **A sibling offender is that item's work** — never copy it into your
  worktree. Let its session finish (or ask the operator to prune a stale
  tree), then re-run.

### Ambient-dirt baselines: pre-existing dirt is never a placement violation

On its own the guard above has no notion of *time*: a dirty main checkout or a
dirty sibling worktree looks the same whether it pre-dates the run or was
written by the child. On a long-lived checkout that holds other items'
in-flight work, that made `parent`/`drive` refuse the common case — a
**never-spawned** child whose own worktree is still empty — for every epic
until the ambient dirt was cleaned (SA-0MWL0XX88000E38K). The guard is
therefore **baseline-aware**.

Before a child's session can write, a *session baseline*
(`_snapshot_foreign_surfaces`) records, for every foreign change surface (the
main checkout plus each registered sibling worktree), the dirty paths, their
porcelain status and the surface HEAD. It is persisted in
`<worktree>/.worklog/session-baseline.json` — under `.worklog/`, so it is never
mistaken for work — and it disappears with the worktree.

- **Baseline lifecycle (one record, four writes).**
  1. **First check of a never-spawned child.** `parent` finds no record and
     records an **ambient** baseline (`_resolve_child_baseline`), so
     pre-existing dirt is never attributed to a child whose session has not
     started.
  2. **Every spawn boundary.** `implement.py start` records it once the
     child's worktree exists and `implement.py drive` refreshes it immediately
     **before** each spawned session, so the session is measured from the
     moment it may first write.
  3. **Sealed when a session's placement gate passes.** `finish` re-records
     the baseline with a `sealed_at` marker the moment its Step 0.5 placement
     gate **passes** (`seal_session_baseline`, SA-0MXK98N5J0078DQ1). The last
     baseline write of a session is therefore its own clean verdict. Only an
     existing record owned by the child is sealed — a hand-driven finish with
     no record writes nothing, and a corrupt or foreign-child record is never
     replaced. Best effort: a missing worktree or unwritable record is a
     warning, never a hard error.
  4. **Evaluated after a session.** The `parent`/`drive` guard compares the
     foreign surfaces against the stored baseline. A **sealed** record proves
     the previous session's gate passed, so once no live session holds the
     child's lock (`_probe_child_lock`) the baseline is re-captured: dirt
     that appeared against that clean verdict cannot be the child's write, and
     refusing it for ever is the SA-0MXK98N5J0078DQ1 livelock (a resumed
     child permanently blocked by foreign dirt written after its session). A
     **live** session keeps the baseline its session started from, and a
     later `finish` seals only on its own passing gate, so an in-session stray
     write is still attributed and refused.
- **Fail-closed cases, stated explicitly.** A baseline that refuses never
  seals, so a child whose own session wrote outside its worktree keeps its
  frozen baseline and stays refused with the existing message naming the
  offending paths. A session that never reached a placement-gate verdict at
  all — a crash, a timeout, a session killed mid-run — leaves an **unsealed**
  record, which `parent` never re-captures: unattributable dirt stays
  fail-closed by design rather than being guessed away. A corrupt, unreadable
  or foreign-child record is never trusted and falls back to the legacy full
  scan.
- **What counts as a post-baseline write.** `_foreign_surface_offenders_since`
  reports only what grew since the baseline: a dirty path that is **new**, a
  path whose porcelain status changed (e.g. `??` → `A`), or a surface whose
  HEAD gained commits ahead of the parent branch. Everything already present
  in the baseline is exempt.
- **Still fails closed.** A genuine post-baseline write — into the main
  checkout or into another item's linked worktree — is still a placement
  violation. The message names the offending paths, the offending sibling
  root(s) and the child's own worktree, and says so when a surface only gained
  commits.
- **Pre-existing dirt is named, never silently buried.** When the offending
  surface also held dirt at the baseline, the violation message adds a
  separate, clearly labelled clause — `PRE_EXISTING_DIRT_CLAUSE` — naming
  those paths and stating that they pre-date the child's session and are not
  attributable to the child. The clause is emitted by both violation builders
  (`_child_main_checkout_violation` via `_format_baseline_violation`, and the
  sibling branch of `_worktree_placement_violation`), always through
  `_printable_path_listing`/`_placement_path_listing`, so a path is never
  listed twice and a violation with no pre-existing dirt carries no pre-dates
  clause (RISE-0MWOIAXAG008HMK3 AC3).
- **Never silently exempts.** A missing baseline is filled with an ambient one
  (the never-spawned child); a corrupt, unreadable or foreign-child baseline is
  **not** trusted, and the guard falls back to the legacy full scan. The
  spawn-failure exemption above still applies unchanged, and only ever for a
  child the driver recorded as having produced no work.

Regression pins for the seal/resume lifecycle (real git repositories, public
`phase_finish`/`phase_parent` verdicts):
`skill/implement/tests/test_session_baseline_seal_resume.py`.

### Per-worktree expected-dirty declarations and submodule surfaces

Every scanned surface is classified with **that worktree's own**
`.pi/skills_extensions/implement/extension.json` → `ignoreDirtyPaths`
declaration, not the root repository's list: `_child_main_checkout_violation`
and the sibling branch of `_worktree_placement_violation` each call
`expected_dirty_paths(<surface root>)`. A linked worktree is a checkout of the
project, so a project's declaration therefore takes effect for the main
checkout and for every sibling alike, and a sibling's declaration can never
silently grant the main checkout an exemption (or vice versa). The
declaration is **additive, never a blanket exemption**: a path that is not
actually dirty is unaffected, and undeclared dirt in the same tree is still
reported. The shared link-farm bootstrap contract that reproduces these paths
in implement, audit-execution and merge-gate worktrees is
[worktree-bootstrap.md](worktree-bootstrap.md).

A dirty **submodule** (gitlink) entry is classified by what changed *inside*
it, not by its bare outer entry. `git status` reports a submodule as a single
path (` M core`) and never names the inner change, so a path-prefix
declaration could never match it. The guard therefore expands each dirty
gitlink into its inner `git status` paths, maps them to outer-relative form
(`core/node_modules`) and classifies those against the same declaration: a
submodule whose only changes are expected-dirty paths (the worktree bootstrap's
`core/node_modules` link farm) is **not** a change surface, while a genuine
inner edit is still reported — by its inner path, not the bare submodule. A
moved submodule pointer (the checked-out submodule HEAD differs from its index
gitlink), an unreadable inner repository, or a clean inner tree with no
explainable expected-dirty change stays **fail-closed** and is reported as the
bare submodule path (RISE-0MWOIAXAG008HMK3 AC1/AC2).

The declarations are pinned by
`skill/implement/tests/test_drive_sibling_worktree_stray.py`
(`TestPerWorktreeExpectedDirtyResolution`, `TestSubmoduleNoiseIsNotASurface`).
The pre-existing-dirt wording is pinned by the same file's
`TestViolationMessageNamesPreExistingDirt` (the `_child_main_checkout_violation`
message contract) and `TestWorktreePlacementViolationPreDates` (the finish-time
sibling branch), plus the two `TestBaselineAwareGenuineStray` cases that now
assert pre-existing dirt appears **only** in the pre-dates clause.

### Driven-child red-gate stop rule

A driven child whose **first** `finish` gate is red because of a failure it
did **not** introduce (e.g. a pre-existing environment-only failure) must stop
after triage: create the work item for the failure, record the blocking
relationship, report — and **stop**. It never runs `implement.py start` for
that item and never edits that item's worktree (or any other item's). The
drive loop already bounds finish retries; this rule is the behavioural
instruction (`AGENTS_GLOBAL.md`, `skill/implement/SKILL.md`), and the extended
placement guard above is its mechanical backstop — even a child that ignores
the rule and starts the triaged item's implementation fails closed the moment
it writes into the sibling worktree.

### Stale worktree debris: the prune remedy

A dirty sibling worktree is only counted as evidence when it could belong to a
**live** session. Two classes of debris never block a clean child
(WL-0MWQLHDOS006CAIH): a registered tree **outside** the repository's worktree
root (`.worklog/worktrees/` — `/tmp` scratch trees, ad-hoc manual checks) and
a tree whose **owning work item is terminal** (`completed`, `in_review`,
`done`, `deleted`), wherever it lives. Unresolvable ownership — no work-item
id in the directory name, or `wl show` unavailable — stays fail-closed, and the
trees are never removed automatically.

`scripts/hygiene_check.sh` reports all three classes so the operator knows
exactly what to remove, in text and in `--json`
(`{"check":"debris_worktrees","status":"notice","outside_root":[…],"terminal_owner":[…],"unresolved_owner":[…],"remedy":…}`),
and prints the remedy. The finding is a **notice**, not a warning: this check
never raises the script's exit code, so every pre-existing check keeps its
exit-code and warning semantics (a checkout may legitimately carry a registered
tree outside the root, e.g. a manual experiment):

```bash
# Run from the main checkout; removal is an operator decision.
git worktree remove <path> && git worktree prune
```

#### Unresolved-owner debris (WL-0MWQXEMY10055KK3)

A third class is a tree **under** the worktree root whose directory name
carries a work-item id (`wl-<ID>-<slug>`, `audit-exec-<ID>`) that `wl show`
reports as **missing** — the owner exists in no worklog. The rule is:

- **Report it.** `hygiene_check.sh` surfaces it as `unresolved_owner`
  (`{"path": …, "work_item": …}`) with the same prune remedy and the same
  exit-code-neutral notice semantics as the other two classes.
- **Keep the guard fail-closed.** Unlike a terminal owner, a missing owner is
  *not* discounted as a foreign change surface: the placement guard keeps
  counting the tree, so a clean epic child can still be refused until an
  operator removes it. This is deliberate — an unattributable dirty tree must
  never be silently ignored — and is pinned by
  `skill/implement/tests/test_drive_sibling_worktree_stray.py`
  (`test_unresolved_owner_is_reported_but_still_fails_closed`).

Only a definitive "not found" answer classifies a tree as
`unresolved_owner`. An owner that cannot be resolved because the worklog
cannot answer at all — no `wl`, a timeout, unreadable output — or because the
directory name carries no id (untagged scratch trees such as `wl-base-check`)
is never guessed: such a tree is unreported here (fail-open) and keeps blocking
the guard (fail-closed).

#### Audit execution worktrees (`audit-exec-*`) and their reaper (SA-0MXL2DU2X0076MVO)

Every audit runs its F3 suite in a throwaway `audit-exec-<id>` worktree
under the host root's `.worklog/worktrees/` and removes it on every *normal*
exit path — the success, red-suite, validation-abort and SIGTERM/SIGINT paths
(`_remove_execution_worktree`, plus the abort handler's
`_cleanup_active_execution_worktree`). A **SIGKILL or an external rc=124
per-audit timeout reaches none of those**, so the directory *and* its
`git worktree` registration persist. `git worktree prune` cannot help: it
only clears registrations whose directory is gone. Measured 2026-12-12 after
one ship session: 18 orphans, 391 MB, all 18 still registered — dead weight
that can never serve a cache hit and slows every later `git worktree`
operation.

The **orphan reaper** (`_reap_orphaned_execution_worktrees`) is the bounded
backstop, with two triggers:

| Trigger | What it does |
|---|---|
| **Audit start** (`_phase_gate`, before the execution worktree is created) | reaps stale entries for the same host and records what it removed in the audit's merge-gate evidence |
| **`scripts/hygiene_check.sh`** (`check_audit_exec_worktrees`) | reports the count, total size and each `audit-exec-*` path, in text and `--json` (`{"check":"audit_exec_worktrees","status":"notice","count":N,"total_bytes":B,"entries":[…],"remedy":…}`) — a notice that never changes the exit code |

**Liveness rule (bounded, never guessed).** Creation writes a sidecar
`audit-exec-<id>.owner.json` recording the owning `pid` and
`created_at`. The reaper decides in this order:

1. the worktree's issue id is the **current run's own** id → kept;
2. the recorded pid is **provably dead** (`os.kill(pid, 0)` raises
   `ProcessLookupError`, or the process is a zombie) → **reaped**
   (`owner_dead`);
3. the recorded pid **answers** → kept (`owner_alive`), however old the
   directory is — a live owner *is* a live audit;
4. no usable pid (no marker, unreadable marker, malformed pid) and the
   directory is **older than** `EXECUTION_WORKTREE_MAX_AGE_DEFAULT`
   (24 h) → **reaped** (`stale_older_than_max_age`); younger → kept.

Each decision is logged on stderr with the target path and its reason, so an
operator can see why a tree went (or stayed). The reaper is **idempotent and
fail-soft**: with no candidates it makes no git calls and reports nothing; a
per-target failure is logged and recorded in the run's report and never
raised, and when the `git worktree list` registration probe itself fails the
target is kept — the reaper never deletes a path it cannot classify. It
removes a registered worktree with `git worktree remove --force` (then
`git worktree prune`) and an unregistered leftover directory directly.

It is a **backstop, never the only cleanup**: `cmd_issue`'s `finally`
still removes the worktree itself on every normal exit (pinned by
`skill/audit/tests/test_audit_runner_exec_worktree_reaper.py`). The existing
orphans measured on 2026-12-12 were **not** deleted by that item — removal
stays an explicit operator decision:

```bash
git worktree remove <path> && git worktree prune
```

Regression coverage: `skill/audit/tests/test_audit_runner_exec_worktree_reaper.py`
and `tests/test_implement_stash_hygiene.py` (`TestAuditExecWorktreeReports`).

## The main checkout is a guarded surface

A linked worktree shares one object store — and, in agent workflows, one
symlinked `node_modules` chain
(`<worktree>/node_modules -> <main>/node_modules`, with
`node_modules/@worklog/shared -> ../../packages/shared`) — with the **main
checkout**. Implementation work therefore happens *inside* the worktree, but
`implement.py finish` necessarily operates on the main checkout: it
fast-forwards `dev`, pushes from it, and removes the worktree afterwards. On
a shared host several agents can be finishing at the same time.

The 2026-10-26 incident showed what that costs when nothing watches the main
checkout: 25 tracked files under `packages/shared/` disappeared from the main
working tree while an unrelated session ran in it, and `wl` itself stopped
working ([RCA](rca-main-checkout-wipe.md)).

### Legitimate mutations (allow-list)

Only these main-checkout mutations are legitimate during a worktree-scoped run:

| Mutation | Actor | Why it is legitimate |
|---|---|---|
| Fast-forward of the main checkout's `dev` to the finished commit | `implement.py finish` Step 5 | Keeps the push baseline current; its own working-tree churn is attributed to finish (`own_churn`) and never aborts. `--ff-only` only, and restored to `origin/dev` if the push fails |
| Writes under `<main-checkout>/.worklog/` | `wl` (comments, status, cache), the finish lock file | Worklog bookkeeping is the store's own surface, never a source change |
| Project-declared expected-dirty paths | the project (`.pi/skills_extensions/implement/extension.json` → `ignoreDirtyPaths`) | Read-only background state the project explicitly declares |
| Nothing else | — | Any other tracked-file deletion or modification is foreign |

### Pre-claim main-checkout guard (`phase_start`)

The finish-side guard above detects a foreign mutation only when a finish is
already in flight. A concurrent session that writes into the main checkout
while **another** item is starting used to stay invisible until the next
finish — at which point an unrelated, otherwise-complete item was blocked
(AH-0MWFH7P4D0058L0A, discovered from AH-0MWEWYZLQ0078G0D).

`implement.py start` now takes a **read-only** snapshot of the main checkout
**before claiming** the item (`_main_checkout_pre_check` →
`_snapshot_main_checkout` + `classify_dirty_tree_relevance`). The classifier
distinguishes **tracked modifications** from **untracked entries** (porcelain
`??`) using a shared porcelain-entry helper:

- **untracked-only** debris never blocks the start: `git worktree add` from
  `HEAD` never carries an untracked path into the child worktree, so it is not
  a worktree-isolation risk — with or without a `## Key Files` section. The start
proceeds and reports the debris (`dirty_worktree_left_behind`,
`left_behind_kind: "untracked"`) with a WARNING naming each path.
- a **tracked** modification that is foreign to the item blocks the start,
  naming every offending path, before any claim or worktree write:
  - a dirty path that overlaps the item's `## Key Files` section, or
  - any tracked-file change when the description has no `## Key Files`
    section (relevance cannot be judged, so the guard stays conservative).
- a mix of untracked entries and at least one tracked modification keeps the
  conservative behaviour above (`left_behind_kind: "mixed"` when it proceeds).

The `left_behind_kind` vocabulary is `untracked` (every dirty path is `??`),
`tracked` (no untracked entries), `mixed` (both), and `clean` (no debris).

Project-declared expected-dirty paths
(`.pi/skills_extensions/implement/extension.json` → `ignoreDirtyPaths`) and
dirt the Key Files prove **unrelated** do not block the start: the existing
operator-changes pass-through is preserved. The guard is strictly read-only
(no worklog write, no stash, no checkout mutation), so a refused start leaves
the item `open` with no assignee and creates no worktree — it never has to
reset a claim. The snapshot and verdict are recorded in
`report["main_checkout_pre_check"]`.

A refused start that needs a human operator is a **structured stop**: the
report also carries `stop_reason: "operator-action-required"` and an
`operator_action` object (`{reason, paths, remediation}`), where `paths` are
the offending dirty paths the classifier named and `remediation` names the
operator's choices — commit, stash, revert or abort — without performing any
of them (the guard remains read-only). `phase_parent` forwards the same
`stop_reason` / `operator_action` to the parent and drive reports and records
a comment on the **parent** epic naming the child, the reason and the
offending paths. `failed_child` stays reserved for genuine child failures, so
the two are distinguishable in `--json` (additive fields only; see the
[implement skill reference](implement-skill-reference.md#structured-operator-action-stop-on-a-refused-child-start-sa-0mx61iylp007ulp3)).

Resuming from inside the item's own linked worktree keeps the historical skip:
the main checkout is not the surface that session writes to.

**Consequences of breaking the invariant.** A foreign write that survives to
a finish blocks that item, and can block unrelated sibling items whose finish
observes the same mutated checkout — the 2026-11 incident blocked the docs item
AH-0MWEWYZLQ0078G0D until the main checkout was restored. Recovery is
documented below: move **your own** changes into the item's worktree, or for
another session's work follow [Cross-item
recovery](#cross-item-recovery) — never stash, commit, revert or discard
another session's work without explicit permission.

### Refused or aborted mutations

| Defect class | Enforcement point | Evidence |
|---|---|---|
| A test run mutates the guarded checkout, or the main checkout of a worktree-scoped run | outer `guarded_run_all` guard and the inner `live_repo_guard` plugin (both snapshot **every reachable checkout**) | `skill/shared/tests/test_git_sandbox.py` (`TestGuardedRoots`), `skill/test/tests/test_guarded_run_all.py`, `tests/test_live_repo_mutation_guard.py` |
| A foreign mutation of the main checkout is observed by `finish` (deletion **or** modification) | finish main-checkout guard (`_snapshot_main_checkout` → `_verify_main_checkout` on every pre-push abort path — `build_failure`, `gate_failure`, `user_abort` — at `pre_push` and at `pre_worktree_removal`; the refactor verify is advisory): aborts loudly, names every offending path and the concurrent-actor evidence, and gives the cross-item recovery path (find the owning session, let it commit or finish, re-run; never restore, stash or discard it — [Cross-item recovery](#cross-item-recovery)); the item stays `open` | `skill/implement/tests/test_finish_main_checkout_guard.py` |
| A foreign mutation of the main checkout exists **before** a start claims its item | pre-claim guard in `phase_start` (`_main_checkout_pre_check`): read-only snapshot + Key-Files-aware classification; refuses, names the offending paths, leaves the item `open` and unclaimed, creates no worktree | `skill/implement/tests/test_phase_start_main_checkout_guard.py` |
| A driven child runs **any** `implement.py` subcommand from outside its declared worktree | confinement chokepoint in `_main` (`_enforce_driven_confinement`, before any phase/mutation): refuses with the declared root, the offending root and the recovery rule; unusable `IMPLEMENT_WORKTREE_PATH` values fail closed; `confinement-check` exposes the same policy as JSON | `skill/implement/tests/test_driven_confinement_guard.py` |
| Two finishes operate on the same main checkout concurrently | per-checkout exclusive `flock` on `<main-checkout>/.worklog/locks/main-checkout.lock` (bounded wait, kernel-released, stale lock files never block): the second finish exits non-zero naming the holder, without touching the checkout or the work item | `skill/implement/tests/test_finish_main_checkout_lock.py` |
| A concurrent finish's full-suite run serialises the others behind the lock | `finish` resolves the dev-push gate's tree-keyed verdict for the would-be-commit tree **before** taking the lock; the push serves it (`verdict=cached`) and the lock covers only commit → fast-forward → push → ancestry assertion (SA-0MWFJS3820032YB4) | `skill/implement/tests/test_finish_main_checkout_lock.py` |
| A finish commit never reaches `origin/dev` (including the rebased replacement hash produced by non-fast-forward recovery) | post-push ancestry assertion (`git merge-base --is-ancestor <commit> refs/remotes/origin/dev`) fails closed: worktree + branch retained, item `open`, refusal comment posted | `tests/test_implement_finish_local_dev_verified_sync.py` |
| A failed push leaves local `dev` pointing at an unpushed commit (the 2026-10-25 orphan shape) | push-failure restore returns local `dev` to `refs/remotes/origin/dev` (`reset --merge` when checked out, never `--hard`; compare-and-swap `update-ref` otherwise) | `tests/test_implement_finish_local_dev_verified_sync.py` |
| A commit is made directly on `dev` in the main checkout (an ad-hoc agent commit or a skill commit helper) | `.githooks/pre-commit` refuses at commit time (zero-width window) **and** the audit/code-review commit helpers refuse before staging (`skill/shared/main_checkout_guard.py`); `ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1` is the operator override (SA-0MWM8XZNI0028SRU) | `tests/test_pre_commit_main_checkout_guard.py`, `tests/test_commit_helpers_main_checkout_guard.py` |
| Unpushed commits already sit on the main checkout's `dev` (the pushed-tip invariant is broken) | `implement.py start` forks the published tip and names the owning work items in its comment; `scripts/reconcile-unpushed-dev.sh` lists them (push default, `--reset` opt-in) (SA-0MWM8XZNI0028SRU) | `skill/implement/tests/test_start_base_resolution.py`, `tests/test_pre_commit_main_checkout_guard.py` |
| A driven child writes to the main checkout instead of its worktree | placement guard in `phase_parent`/`phase_drive`: fails closed, names the offending paths, does not advance the parent | `skill/implement/tests/test_implement_parent_safety.py` |
| A periodic/operator check of main-checkout hygiene | `scripts/hygiene_check.sh`: `main_checkout_lock`, `tracked_deletions` and `pack_garbage` checks (human and `--json`) | `tests/test_implement_stash_hygiene.py` |
| Stale `.git/objects/pack` debris from interrupted pack operations (orphaned `tmp_pack_*`/`tmp_idx_*`/`pack-*.tmp` and stale `fetch-pack` `*.keep` files) silently grows the store | `scripts/hygiene_check.sh` (`check_pack_garbage`): age-based staleness (`HYGIENE_PACK_GARBAGE_MIN_AGE_SECONDS`, default 3600) and total-size threshold (`HYGIENE_PACK_GARBAGE_MAX_MB`, default 256); read-only, fail-open, reports count/size/paths/first keep line/remedy in text and `--json` (`{"check":"pack_garbage","status":"warning",…}`) | `tests/test_implement_stash_hygiene.py` (`TestPackGarbageReports`) |
| An interrupted automation leaves a staged/untracked `standups/YYYY_MM_DD.md` in the main checkout, tripping `placement_violation` on an unrelated finish (the 2026-12-14 standup incident) | the standup commit helper is atomic and guard-safe (temporary-worktree route, SA-0MXNY876T002HFKY); residue from an interrupted run is cleared by the documented recovery path — operator-override commit, or unstage and remove then re-run the standup: [standup recovery](standup-skill-reference.md#recovering-a-leftover-standup-report); the blocked `finish` re-runs once the checkout is clean | `tests/test_standup_recovery_docs.py` |
| The shared workspace build output is missing, breaking `wl` | `wl` preflight (`src/cli.ts` in ContextHub): one actionable diagnostic and a non-zero exit instead of `ERR_MODULE_NOT_FOUND` | `tests/cli/missing-shared-dist.test.ts` (ContextHub), [dev note](https://github.com/SorraTheOrc/ContextHub/blob/dev/docs/dev/wl-shared-dist-diagnostic.md) |

The finish-side details (report keys `report["steps"]["main_checkout_guard"]`,
`report["steps"]["main_checkout_lock"]`, `["local_dev_fast_forward"]`,
`["local_dev_restore"]`, `["full_suite_prelock"]` and `["ancestry_assertion"]`,
the `own_churn` allow-list, the per-checkout lock contract (which excludes the
dev-push full-suite run — SA-0MWFJS3820032YB4) and the refusal-recovery path)
are documented in the
[implement skill reference](implement-skill-reference.md#finish-main-checkout-guard-wl-0mvpadz1z000fosg-ac3)
and its
[verified sync / ancestry assertion section](implement-skill-reference.md#verified-reversible-local-dev-sync-and-post-push-ancestry-assertion-sa-0mvpzg7a0000n66u).

### The mid-run fast-forward race (full-suite verification)

`implement.py finish` fast-forwards the **main checkout's** local `dev` to the
finished commit (`git merge --ff-only`). A full-suite run whose *working
directory* is the main checkout reads source files lazily while it executes,
so a sibling finish's fast-forward can swap those files **mid-run**: the suite
starts at commit X, reads some files at commit Y, and reports failures that
exist in neither tree — a **mixed-tree phantom** (WL-0MVSPZ1FH000RWET, found
while verifying WL-0MVSLXT79008D4X6).

The evidence (WL-0MVSLXT79008D4X6): the canonical suite reported 4 failures in
`tests/herdr/send-to-pi.test.ts` and `tests/herdr/settings.test.ts` at commit
`1abe9618` while the identical tree passed green in an isolated worktree
minutes earlier. The failures were not reproducible from any single commit —
the run had observed the main checkout moving under it.

**Mitigation — full-suite verification never runs in a moving main checkout:**

1. **Post-push verification is read-only.** `finish` resolves the full-suite
   verdict from the per-repo cache for the pushed *tree*
   (`_resolve_post_push_verification` → `query_cached(...)`) and **never
executes a suite** (`verification["executed"] is False`). The dev-push pre-push
   hook already ran the suite against the exact pushed commit and cached it.
2. **The audit skill's F3 cache-miss auto-execution runs in an isolated
   worktree.** On a full-suite cache miss the audit creates a fresh
   **detached** worktree at `origin/dev`
   (`_create_execution_worktree`, `ctx.execution_root`) and executes the suite
   there — never in the audited (main/launch) checkout. The worktree is
   removed after the run.
3. **The isolated run writes straight into the main checkout's cache.** Since
   the cache namespace was unified (SA-0MVEJIRZ60017H4V) a linked worktree
   resolves the main checkout's `.worklog/cache`, so the run's entries are
   immediately visible to read-only consumers and later audits — no graft
   needed. `mirror_cache_entries` (the historical graft for the split
   namespace, where the execution worktree's `<git-dir>/test-cache` used to
   vanish with the tree) is now a no-op for linked worktrees, kept as a
   safety net for checkouts whose cache directories genuinely differ.
4. **A verdict observed while its checkout moved is quarantined.**
   `run_cached` snapshots the guarded checkout around every executed run
   (`snapshot_own_checkout` / `compare_own_checkout_states`) and, when HEAD or
the tracked tree moved, discards the mixed verdict: nothing is cached under
   either state, the run reports `state_changed_during_run` with the distinct
   exit code `75` (`EX_TEMPFAIL`), and triage never mints a `test-failure` item
   from it.
5. **Triage suppresses known phantoms.** The triage helper
   (`skill/triage/scripts/check_or_create.py`) refuses to create or enhance a
   critical `test-failure` item when the payload carries an explicit phantom
   signal (`state_changed_during_run`, or a `phantom: true` flag), returning
   `suppressed: true` with the reason instead. Genuine failures on a stable
   checkout triage exactly as before.

Implementing code: `skill/implement/scripts/implement.py`
(`_resolve_post_push_verification`), `skill/audit/scripts/audit_runner.py`
(`_create_execution_worktree`, `_run_tests_via_test_skill(mirror_to=…)`),
`skill/test_cache.py` (`STATE_CHANGED_EXIT_CODE`, `mirror_cache_entries`) and
`skill/triage/scripts/check_or_create.py` (`detect_phantom`). `.githooks/pre-push`
still runs the full suite in a worktree and mirrors it (`mirror_suite_cache`),
which the audit graft mirrors rather than replaces.

### Residual risk

The RCA proved the *silence* mechanism (a worktree-scoped run could mutate the
main checkout without any guard noticing) and named the surviving mechanism
class — a worktree-scoped `npm run build` whose postbuild re-anchors onto the
main checkout (`scripts/install-herdr.sh`) combined with the nested
`node_modules` symlinks — but **no single command could be reproduced** from
the surviving evidence. The mitigation is therefore detection-first: the
guards above refuse or abort the *effect* (a mutated main checkout) whatever
the trigger was. Residual risk: a mutation performed while no finish/guard is
running stays undetected until the next hygiene check
(`scripts/hygiene_check.sh`) or finish run notices it.

## Cross-item recovery

The finish main-checkout guard refuses to commit, fast-forward or push when the
main checkout carries tracked-file changes this run did not make. In a
multi-session checkout that dirt almost always belongs to a **concurrent
session** that has not committed yet, so it is never yours to restore, stash or
discard. This section is the recovery path for that **cross-item** case; the
next section is the narrower pure-mutation case (a build/install artefact with
no owning session).

### The refusal

`_main_checkout_guard_message()` reports the verify stage, every offending path
(bounded to 20 lines plus `… and N more`), the `Concurrent actor evidence:`
line and the cross-item recovery clause:

> Recovery: these changes belong to another session …; never restore, stash or
> discard them.

The guard is read-only — it never edits, restores or stashes the offending
path — and `finish` aborts before committing, fast-forwarding or pushing, so
the work item stays `open`.

### Identify the offending session

Start from the `Concurrent actor evidence:` line:

- **A named owner** (`work item WL-…`, a session, or a pid whose cwd is the
  main checkout) is the session to wait for. A driven child is correlated to
  its item by Key-Files overlap or by its `IMPLEMENT_WORKTREE_PATH` in
  `/proc/<pid>/environ`.
- **`unknown`** means the lookup was inconclusive. Find the owner yourself:
  - `cat .worklog/worktrees/*/.implement_state.json` — every live session
    records its `work_item_id`, `worktree_path` and `repo_root` there;
  - `wl list --status in-progress` — a claimed item names its assignee;
  - the main-checkout lock holder and live processes whose cwd is the main
    checkout.

### Wait, then re-run

1. Take the refusal to the owning session (its pane or work item) and let it
   commit its work through `implement.py finish`.
2. Once that session has committed, or after the operator prunes a stale
   session, the path is no longer uncommitted dirt and the guard passes.
3. Re-run `implement.py finish <your-id>` from **your** worktree.

### Never

- Never `git checkout --` or `git restore` a path another session is working
  on — restoring it destroys uncommitted work.
- Never `git stash`, commit or revert another actor's changes.
- Never copy a sibling worktree's work into your own tree.

### Enforced routes and advisory routes

| Route | Status | Enforcement |
|---|---|---|
| Any `implement.py` subcommand run by a driven child outside its declared worktree | **enforced** — refused before any phase runs (hence before the first mutation) | chokepoint `_enforce_driven_confinement` in `_main`; query it with `implement.py confinement-check --path <target>` |
| A `write`/`edit` tool call targeting a path outside `IMPLEMENT_WORKTREE_PATH` | **enforced** — blocked before the write lands (fail closed on an unusable declaration) | bundled pre-edit extension (`skill/implement/extensions/worktree_confinement.ts`) |
| A `bash` redirect (`>`/`cp`) writing outside the worktree | **advisory** — a shell redirect cannot be classified reliably | placement scan and finish main-checkout gate, after the fact |
| A finish whose **own** changes were left in the main checkout (own-finish variant) | **advisory** — documented recovery, not a hard block | tracked by `SA-0MWRCSJK8000H9HA`; see [Recovery when work landed in the main checkout](#recovery-when-work-landed-in-the-main-checkout) |

## Recovery: the main checkout was mutated

This mirrors exactly what the incident session did, in order. It applies **only
when the mutation is not another session's work** — a pure build/install
artefact or a deletion with no owning session. When the `Concurrent actor
evidence:` line names a session (or says `unknown` while a live session exists),
use [Cross-item recovery](#cross-item-recovery) instead: restoring another
session's uncommitted work destroys it.

1. **Inspect before touching anything** — confirm the change is pure:

   ```bash
   cd /abs/path/to/main-checkout
   git status --porcelain=v1          # deletions show as " D <path>"
   git diff --stat                    # verify no local edits you need
   ```

2. **Restore tracked deletions from HEAD** (only for a pure mutation with no
   owning session — never stash or reset, and never restore a path another
   session is working on):

   ```bash
   git checkout -- packages/shared   # or an individual `git checkout -- <path>`
   ```

3. **Rebuild the gitignored shared build output** (`wl` resolves
   `@worklog/shared/*` from it):

   ```bash
   npm run build:shared
   wl show <any-id> --json           # proves wl resolves again
   ```

4. **Confirm the checkout is hygienic** (no held finish lock, no tracked
   deletions, no orphaned stashes):

   ```bash
   scripts/hygiene_check.sh          # add --json for machine-readable output
   ```

5. **Re-run the interrupted step** — `implement.py finish <id>` from the
   worktree, or the original `wl`/plan command. A `finish` that observed the
   mutation has already aborted and left the work item `open`.

## Recovery when work landed in the main checkout

This is the **own-work** variant: the changes are yours, left in the main
checkout instead of your worktree. If the changes belong to another session,
use [Cross-item recovery](#cross-item-recovery) instead — never copy or discard
another actor's work.

1. Read the failure message — it names the offending paths.
2. Move **your** changes into the child's worktree:

   ```bash
   cd /abs/path/to/main-checkout/.worklog/worktrees/wl-<WIP-id>-<slug>
   # copy the named paths in, then restore the main checkout:
   git -C /abs/path/to/main-checkout checkout -- <path>      # if tracked
   rm /abs/path/to/main-checkout/<untracked-path>            # if untracked
   ```

3. Re-run the child implementation from inside the worktree.
