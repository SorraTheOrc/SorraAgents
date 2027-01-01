# Test Groups

> **Work item:** SA-0MUJKF2HP001BR51 — Provide targeted test groups for
> stage-aware testing (avoid full-suite Phase 2 timeouts).

## Overview

Named test groups let agents and CI run a *targeted subset* of the full test
suite, selected either explicitly via `--group <name>` or implicitly from
changed files.  Groups are defined per-project in
`.pi/test-config.json`.

## Schema

```jsonc
{
  "timeoutPerCommand": 1500,
  "groups": {
    "<group-name>": {
      "description": "Human-readable description.",
      "commands": [
        "pytest -q -r a --disable-warnings <path>"
      ],
      "paths": [
        "skill/audit/**"
      ]
    }
  }
}
```

| Field        | Type     | Required | Description                                                    |
|------------- |----------|----------|----------------------------------------------------------------|
| `description` | string | No       | Human-readable group description (informational only).         |
| `commands`    | string[] | Yes      | Non-empty list of test commands to run for this group.         |
| `paths`       | string[] | Yes      | Glob patterns that, when matched by changed files, trigger this group's selection. |

### Special groups

- **`full`** — the fallback group.  Its commands are resolved at runtime from
  the existing `full_suite_commands` resolution (extension → pytest → node →
  npm).  If not defined in config, it is injected automatically with
  `paths: ["**"]`.

### Path patterns

Path patterns use Python's `fnmatch.fnmatchcase`:

| Pattern         | Matches                           |
|-----------------|-----------------------------------|
| `skill/audit/**` | Anything under `skill/audit/`     |
| `skill/test_cache.py` | Exact file match             |
| `**`              | Everything (used by `full`)       |

## CLI

### `--group <name>`

Run a named test group:

```bash
python3 run_tests.py --group audit
```

The group's commands override suite-based resolution.  The group name is
recorded in the cache key as `type: group:<name>` so cached entries for
different groups never collide.

### `--list-groups`

Print available group names (one per line) and exit:

```bash
python3 run_tests.py --list-groups
# Output:
# audit
# full
# test
```

When no groups are defined, prints a message and exits 0.

## Changed-file → group selector

When `run_tests.py` is invoked with `--scope changed` (or when
`implement.py finish` runs in iteration mode), the selection follows this
order:

1. **Named group union** — changed files are matched against each group's
   `paths` spec, and **every** matching group is selected (not the smallest
   one). Group commands run in sorted group-name order and are de-duplicated,
   so a group matching several changed files contributes once.  The `full`
   group is excluded from selection — it is the implicit fallback.  A changed
   file outside the union of the matched groups' `paths` is unioned in from
   step 2, so a mixed change set still runs the file-level selection.  Test
   files that union already covers — a file under a matched group's `paths`
   that an outside change maps to (by convention or by the import graph) —
   are **not** re-emitted in a file-level command, so a coarse group suite is
   never paid for twice (SA-0MXV07CLW0006KIC).  The fail-closed
   `CHANGED_SCOPE_GROUP_INCOMPLETE` fallback still triggers for outside
   files that have no runnable selection at all.  A group-only match emits
   exactly the group commands — the historical single-group result
   (SA-0MVEJIHIG003WTH9).
2. **Changed-file → test-file selector** — the convention mapping
   (source file → test file) is tried.  It understands pytest
   (`test_*.py`), node (`*.test.mjs`) and vitest/TypeScript
   (`*.test.ts` / `*.spec.ts`) files, and includes new (untracked) files.
3. **Full suite fallback** — when neither group nor file-level selection
   produces a subset, the full suite runs, and the warning names the
   specific reason.

`suiteCommands` **does not disable** this selection: it defines the full
suite only.  A repo may therefore declare both `suiteCommands` and `groups`
and still get a `scope: changed` run when a group's `paths` match the
change (SA-0MVL7YOMJ006UMDO).

### Examples

| Changed files                          | Selected group(s) | Rationale                           |
|---------------------------------------|---------------|-------------------------------------|
| `skill/audit/scripts/audit_runner.py` | `audit`       | Matches `skill/audit/**`            |
| `skill/test/tests/test_foo.py`        | `test`        | Matches `skill/test/**`             |
| `skill/audit/scripts/audit_runner.py` + `skill/test/scripts/run_tests.py` | `audit` + `test` | Both groups' `paths` match |
| `docs/guide.md`                        | *full*        | No group matches → fallback         |
| `package.json`                         | *full*        | No group matches → fallback         |

## Integration with `implement.py finish`

During the build → test → commit loop in `implement.py finish`, the `run_tests`
function (with `scope="changed"`) now tries group selection *before* the
existing changed-file → test-file selector.  It calls the test skill's
`changed_scope_selection()` directly rather than re-deriving the union, so the
finish gate runs the **union of every matched group** — the same command set
`run_tests.py --scope changed` produces for the same change set.  This means a
cross-skill change runs each affected group's suite instead of one arbitrary
pick, while a single-skill change still runs only its own group instead of
every test in the repo (SA-0MVEJIHIG003WTH9).

The full suite remains the **integration gate** before pushing to `dev`:
`implement.py finish` validates changed scope only, the pre-push hook runs
`run_tests.py --scope full`, and the ship release gate re-runs it on the
merged dev→main tree (SA-0MVECQUGF0064U81).

## Cache key compatibility

Group-scoped runs are keyed independently: the cache key includes
`type: group:<name>` (e.g. `type: group:audit`), so cached entries for
different groups never collide, and a group run never overwrites a full-suite
cache entry.

## Testing

Tests live in `skill/test/tests/test_run_tests_groups.py` and cover:

- Group config reading and schema validation.
- CLI `--group` and `--list-groups` argument handling.
- Changed-file → group selector logic (matching, union across groups,
  fallback).
- `implement.py` import-level integration checks.
- `group_commands` and `group_scope_commands` resolution.
