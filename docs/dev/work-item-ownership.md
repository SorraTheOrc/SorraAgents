# Work-item repository ownership

Every work item has exactly one owning repository: the repository whose code its acceptance criteria will change. This page is the reference for that
rule, the ownership-resolution helper that implements it, and the
cross-repository procedure for creating an item discovered in another
repository. The rule itself is stated in
[`AGENTS_GLOBAL.md`](../../AGENTS_GLOBAL.md).

Related: [worklog sync](worklog-sync.md),
[worklog cross-project protection](worklog-cross-project-protection.md),
[`skill/shared/work_item_ownership.py`](../../skill/shared/work_item_ownership.py).

## The ownership rule

A work item is created in the repository **whose code its acceptance criteria
will change** — never in the repository whose checkout merely discovered it.

A discovered item that belongs to another repository is created in **that**
repository's worklog, with `discovered-from:<origin-id>` recorded in the
description for traceability. It is never created in the discovering
repository: a repository's backlog must contain only work deliverable in that
repository, so the item, its ACs and its audit trail live beside the code
that will satisfy them.

`discovered-from:<origin-id>` keeps the discovery link visible on the target
item — it names the item whose work surfaced the new one, so a producer
reading the target repository's backlog can trace why the item exists.

## Creation-site guidance

Every agent-driven creation site states the ownership rule and links this
reference plus the shared helper — the procedure is stated once here, not
restated in each skill:

- [implement](../../skill/implement/SKILL.md) — discovered work (also
  `discovered-from:<work-item-id>`).
- [intake](../../skill/intake/SKILL.md) — new-item creation (also
  `discovered-from:<origin-id>`).
- [plan](../../skill/plan/SKILL.md) — child creation; a child created under
  `--parent` inherits the parent item's repository.
- [triage](../../skill/triage/SKILL.md) — owning-store resolution before creating.
- [agent-log-review](../../skill/agent-log-review/SKILL.md) — recommendations file
  against the analysed project's owning repository.
- [refactor](../../skill/refactor/SKILL.md) — owning-store resolution for smell
  items.
- [audit](../../skill/audit/SKILL.md) — created chores and `discovered-from` gap
  items target the audited project's owning repository.

Each site resolves the owning store through
[`skill/shared/work_item_ownership.py`](../../skill/shared/work_item_ownership.py)
and passes it as `--worklog-dir`; unresolved ownership falls back to the
current repository's store with a warning (see
[Safe-fallback policy](#safe-fallback-policy)).

## Ownership resolution (source of truth)

The shared ownership-resolution helper
[`skill/shared/work_item_ownership.py`](../../skill/shared/work_item_ownership.py)
is the source of truth for resolving the owning repository at creation time.
Creation sites (triage, agent-log-review, refactor, audit) call
`resolve_creation_target(...)` and pass the returned
`WorklogOwner.worklog_dir` as `--worklog-dir`.

`resolve_creation_target(*, parent_id=None, repo_root=None, owning_path=None,
prefix=None) -> WorklogOwner` resolves in this order (highest precedence
first):

1. **`parent_id`** — a child created under `--parent` inherits the parent
   item's repository (its prefix is resolved through the shared
   prefix-to-sibling scan in `shared.status_lifecycle`).
2. **`repo_root`** — an explicit repository root with an initialised
   `.worklog` store.
3. **`owning_path`** — the git top-level containing the path whose code will
   change, when that repository has an initialised `.worklog` store.
4. **`prefix`** — the shared prefix-to-sibling scan
   (`status_lifecycle.SIBLING_SCAN_ROOT`).
5. **cwd-chain safe fallback** — the current repository's initialised store
   (see [Safe-fallback policy](#safe-fallback-policy)).

Each supplied evidence source is tried in order and unresolved evidence falls
through to the next. A worktree's committed `.worklog/` (configuration only,
never an `initialized` marker or store) is never an owner: a path inside an
implement worktree falls through to the main checkout's initialised store.

`WorklogOwner` carries `repo_root`, `worklog_dir`, `resolved` and `reason`.
`resolved` is `True` only when ownership was positively determined.

## Safe-fallback policy

Unresolved ownership is **never silent** and never guesses a foreign
repository. When no evidence source resolves, the helper returns the
**current** repository's initialised store (or `worklog_dir=None` when no
initialised store exists anywhere on the cwd chain) with `resolved=False`, a
non-empty `reason`, and a logged `WARNING`. A creation site therefore writes
into the current repository's store at worst — never into a foreign
repository's store — and the warning surfaces the unresolved case for a
human or producer to correct.

## Cross-repository creation procedure

Creating an item in a repository other than the discovering one runs `wl sync`
**before and after** creation, both times **from inside the target repository
root**:

```bash
# 1. Resolve the owning repository (shared helper, or the prefix-to-sibling
#    scan when creating by hand) and change into it.
cd /path/to/target-repo

# 2. Sync the target store BEFORE creation, from inside the target repo root.
wl sync

# 3. Create the item in the target repository's store, recording provenance.
wl create --worklog-dir /path/to/target-repo/.worklog "<title>" \
  --description "Discovered while working on <origin-id>. discovered-from:<origin-id>"

# 4. Sync again AFTER creation, still from inside the target repo root, so the
#    new item is published to the target repository's worklog ref.
wl sync
```

The procedure is `wl sync` before and after creation, from inside the target
repository root, using `wl create --worklog-dir <target>/.worklog`.

Why the cwd requirement is mandatory: the `wl` CLI's cross-project sync guard
`assertDataFileInCwdRepo` (ContextHub, WL-0MSAH26DD001XXST) compares the git
repository of the process cwd with the git repository owning the
`--worklog-dir` data file and fails loudly when they differ. Without it,
`wl sync --worklog-dir <target>/.worklog` run from inside a different
repository fetched the *cwd* repository's remote worklog ref and merged it
into the target's database — polluting it with foreign-prefix items — then
pushed the polluted union back. The guard refuses with `Cross-project sync
blocked` and tells you to run `wl sync` from inside the data file's
repository. Running `wl sync` from inside the target repository root is
therefore required; `--worklog-dir` alone does not satisfy the guard.

## Sync-guard interaction

- `wl sync` resolves its store from the process cwd unless `--worklog-dir` is
  given, and `assertDataFileInCwdRepo` rejects any run whose data file lives
  in a different git repository than the cwd. See
  [worklog cross-project protection](worklog-cross-project-protection.md) for
  the guard rails (repo-context guard, sync prefix filter, foreign-item
  cleanup).
- Skill creation sites inject `--worklog-dir` from
  `resolve_creation_target` (see
  [worklog sync](worklog-sync.md#worklog-dir-resolution-for-skill-scripts)),
  so creation lands in the owning store regardless of cwd. A manual `wl sync`
  of another repository's store still requires `cd` into that repository
  root — do not weaken or bypass the guard.
- Provenance is recorded on the item's description as
  `discovered-from:<origin-id>`; the item itself lives in the owning
  repository's store and worklog ref.
