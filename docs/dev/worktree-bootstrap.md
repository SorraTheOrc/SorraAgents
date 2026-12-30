# Shared worktree bootstrap contract (expected-dirty link farm)

Every harness worktree that executes a project's test suite — the implement
worktree created by `implement.py start`, the audit execution worktree
(`audit-exec-<id>`) and the merge-gate integration worktree
(`audit-merge-<id>`) — must reproduce the project's declared expected-dirty
link farm from the populated host checkout. Doing so makes a cold-cache audit's
suite result authoritative: a green or red verdict comes from the project's
code and tests, not from paths the audit happened to bootstrap differently.

## The declaration

A project declares the paths its framework materialises in
`.pi/skills_extensions/implement/extension.json`:

```json
{"ignoreDirtyPaths": ["core/node_modules"]}
```

The list is parsed once in `skill/shared/expected_dirty.py`
(`expected_dirty_paths` / `expected_dirty_paths_best_effort`); `implement.py`
keeps its public wrappers as delegations, so the parser is single-sourced.
Malformed JSON or a malformed value is warned and treated as no declaration by
the worktree materialiser — never fatal.

## The shared convention

`skill/shared/worktree_deps.py::materialise_expected_dirty_paths(worktree, host)`
links every declared path:

1. The declaration is read from the **worktree being prepared** (it carries the
   audited or implemented commit), never from the host checkout.
2. When the host checkout has a **directory** at the declared path and the
   worktree has neither a file nor a link there, create
   `<worktree>/<path>` as a symlink to `<host>/<path>`. A pre-existing symlink
   whose target moved is reconciled; a real file or directory at the target is
   **never** overwritten.
3. **Symlinks only:** never copy, never install, never invoke a package manager
   inside a worktree (SA-0MSGS763C006SM1B).
4. **Best-effort and fail-open:** a missing host source, a non-directory source,
   an invalid entry or a symlink failure is reported and never aborts the
   implement start, audit or merge.

Every outcome is one greppable evidence line appended to the caller's evidence:
`declared path linked: <path>`, `declared path skipped: <path> (<reason>)`
(`absent in host`, `not a directory in host`, `target already exists`,
`already linked`, `invalid declaration entry`),
`declared path materialisation failed: <path> (<err>)`, or
`no expected-dirty declaration — nothing to materialise`.

## Ordering

Materialisation runs **after** tracked submodules are initialised
(`_ensure_worktree_submodules`) and **before** the build and test-suite run
(and before the root `node_modules` symlink). A symlink created inside a
still-empty gitlink blocks `git submodule update --init`
(SA-0MVTOR53E003IIEQ), so the ordering is mandatory in both audit worktrees.

## The three worktree surfaces

- **Implement worktree (`implement.py start`)** — reproduces the link farm
  through the shared nested-`node_modules` discovery bootstrap
  (`skill/shared/worktree_deps.py::iter_nested_node_modules` /
  `ensure_nested_node_modules_symlinks`, re-exported by `implement.py`), and
  classifies paths declared under `ignoreDirtyPaths` as expected-dirty in its
  dirty-tree and placement gates ([worktree-isolation.md](worktree-isolation.md)).
- **Audit execution worktree (`audit_runner.py::_create_execution_worktree`)** —
  a fresh detached checkout at `origin/dev`; calls
  `materialise_expected_dirty_paths` after `_ensure_worktree_submodules` and
  before `_provision_worktree_dependencies` / build / test.
- **Merge-gate integration worktree (`audit_runner.py::_integrate_into_dev`)** —
  the integration checkout; calls the same helper at the same point before
  build / test, so the merge gate cannot fail on the same missing link farm.

For the observed `core/node_modules` case the link is also reachable by the
discovery-driven submodule/nested-`node_modules` provisioner
(`_link_submodule_node_modules` / `_provision_worktree_dependencies`), which
runs at the same site; the materialiser then reports it as
`already linked`. The declaration-driven helper is the general case that also
covers declared paths that are not named `node_modules` (for example
`.llm-wiki/`).

## Why it matters

A cold-cache audit runs the suite in a fresh worktree with no cached green run
and no host `node_modules`. Without the link farm, a repository whose suite
pins its declaration (tce-the-rising's
`tests/infra/implement_extension_declaration.test.ts`) fails on
`core/node_modules` in the execution worktree even though the populated
checkout is green. In strict mode that phantom failure became a blocking
critical `test-failure` item and blocked closure of otherwise-complete work
(SA-0MWQZGZ83001RSO6 / SA-0MX4KM3UH009QG5N). Reproducing the declared
expected-dirty link farm on every surface makes the cold-cache suite signal
authoritative.

The contract is read-only with respect to the audited repository: only the
runner's own throw-away worktree is populated, never the host checkout, and no
consumer repository tests or documentation are modified.

## Tests and references

- Shared parser: `skill/shared/tests/test_expected_dirty.py`.
- Materialisation helper: `skill/shared/tests/test_worktree_deps.py` and
  `skill/shared/tests/test_expected_dirty_materialise.py`.
- Audit wiring: `skill/audit/tests/test_audit_runner_worktree_dependencies.py`,
  `skill/audit/tests/test_audit_runner_execution_worktree_host.py` and
  `skill/audit/tests/test_audit_runner_merge_gate.py`.
- Audit runbook: [audit-skill-reference.md](audit-skill-reference.md).
