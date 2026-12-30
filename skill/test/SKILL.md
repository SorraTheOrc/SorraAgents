---
name: test
description: "Run the full test suite in quiet mode; triage failures into critical work items. Use when: 'run all tests'."
---

Purpose
-------

Deterministic loop for verifying "the full project test suite passes" before
marking any work item `in_review`. Every failing test is fixed, removed (if
useless), or escalated with a clear justification.

**Part of the contract:** every run is cached per-repo (git state + 2h TTL) and
consumed read-only by the audit skill to auto-verify execution-dependent ACs —
the pre-`in_review` suite pass MUST therefore go through this skill. This is the
[Test execution policy](../../AGENTS_GLOBAL.md#test-execution-policy) made
enforceable: agents must never invoke test commands directly, and the rule is
guarded by the deterministic conformance test
`tests/test_test_skill_directory.py`. A direct ad-hoc invocation does not
populate the cache, so the audit cannot auto-verify those ACs (it auto-executes
the suite on a cache miss — F3 — or the operator attests with `--green-run HEAD`;
it never hard-blocks — F4).

Inputs
------

- Optional: work-item id for triaged `test-failure` children (`parent_work_item_id`); `--rerun-failures` checks flakiness before triage.
- Optional: `--type full|unit|smoke|<local-type>` (default `full`) selects the command profile; `--scope full|changed` (default `full`) selects full-vs-changed within it.

Outputs
-------

- Structured per-failure records (JSON).
- Critical `test-failure` items created/linked via the triage helper `check_or_create.py` (no duplicates).
- A green full test suite, or a report of items requiring explicit permission.

References
----------

- Runner: `$(skill_path test)/scripts/run_tests.py` · Usefulness: `$(skill_path test)/scripts/evaluate_usefulness.py` · Triage: `$(skill_path triage)/scripts/check_or_create.py`
- Canonicalization: `../test_runner.py` · Anti-patterns: [Test Writing Guidelines](../shared/test-writing-guidelines.md)
- Tool output: [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result
- Deep implementation detail (resolution order, caching, concurrency, scope, mutation guard): [docs/dev/test-skill-reference.md](../../docs/dev/test-skill-reference.md)

Workflow
--------

### 1. Run the full suite in quiet mode

```bash
python3 $(skill_path test)/scripts/run_tests.py --json
```

**Project-root resolution:** the runner targets the invoking project (see
[docs/dev/test-skill-reference.md](../../docs/dev/test-skill-reference.md)).

**Suite-command resolution order (F2):** `full_suite_commands(project_root)`
resolves in this order:

1. **`.pi/test-config.json`** (repo root) — `suiteCommands` overrides convention
   detection entirely and is returned **verbatim** (no extra command appended).
   A pinned list that leaves hidden skill-test dirs uncovered records a
   non-fatal notice (`hidden_skill_tests_uncovered`) naming them. `groups` and
   `timeoutPerCommand` are project-owned.
2. **pytest** — `pytest -q -r a --disable-warnings` (canonicalised via
   `canonicalize_quiet_test_command`) only when the repo declares a pytest
   suite (`pytest.ini` / `[tool.pytest.ini_options]` / pytest-style
   `tests/**/test_*.py`).
3. **Hidden project-local skill tests** — exactly **one** extra quiet pytest
   command scoped to every `.pi/skills/<name>/tests` (or `test`) dir that
   exists and holds a `*.py`. pytest's default `norecursedirs` includes `.*`,
   so naming the dirs **explicitly** collects them while the default pass
   prunes them. Full scope only; a candidate already collected by the
   project's own `testpaths`/`addopts` is dropped (no double execution).
4. **Node suite dirs** — `node --test "tests/node/**/*.mjs" ...` for dirs that
   **exist** (glob patterns required; node v22 rejects a bare dir).
5. **npm-test convention** — `npm --silent test` when `package.json` declares a
   `test` script and nothing above resolved.

An empty resolved set is **not** an error: the runner reports zero commands
with the stable `no_suites_detected` notice, exits 0, and the dev-push gate
passes without `TEST_SCOPE_SKIP=1`. Deep detail (D3 project-local authority,
notice schema, double-execution rules): [docs/dev/test-skill-reference.md](../../docs/dev/test-skill-reference.md).

Output: JSON with per-suite results and a flat `failures` array (`test_name`,
`stdout_excerpt`, `stack_trace`).

**Background test runs.** When a suite is launched in the background, wait
completion-aware via `../shared/wait_for_job.py` per the shared
[background job etiquette](../shared/background-job-etiquette.md) — never a
fixed `sleep N` poll.

### 1a. Typed runs (`--type`)

`--type <T>` selects the command **profile**; `--scope full|changed` selects
within it (the two axes are orthogonal):

| Type | Meaning | Populates full-suite cache? |
|------|---------|-----------------------------|
| `full` (default) | The complete project suite. Bare `/skill:test` = `--type full`. | **Yes** — the only audit-accepted evidence. |
| `unit` | The convention unit subset (`tests/unit`) or the local extension's `unit` commands. | No — independent cache key. |
| `smoke` | The convention smoke subset (`tests/smoke`) or the local extension's `smoke` commands. | No — independent cache key. |

- Use `unit`/`smoke` during implementation for fast feedback; `full` (or bare
  `/skill:test`) at the pre-`in_review` gate and before release.
- Additional types (`dev`, `e2e`, …) are project-local; the skill dispatches
  any locally-defined type. Only `--type full` writes the audit-accepted cache
  entry — non-`full` runs use independent keys and record `type`, so a partial
  run can never satisfy a "full test suite passes" AC.
- An unknown type exits non-zero, listing the allowed values.

**Local extension contract.** Type→command maps live in
`<project_root>/.pi/skills_extensions/test/extension.json`:

```json
{ "types": { "unit": ["npx vitest run --project unit"], "e2e": ["npx playwright test"] } }
```

Values are a command string or a non-empty list. An extension that omits a
requested minimum type fails naming the type and file (never silently runs the
full suite); an omitted `full` type falls back to the suite commands. Full
contract: [skill-extensions.md](../../docs/dev/skill-extensions.md).

**Per-file command routing (`fileCommands`).** Changed-scope selection can
route each matching changed file through a repo-declared command instead of the
convention command. Declare an ordered list in the same extension file:

```json
{
  "fileCommands": [
    {
      "pattern": "tests/**/*.test.ts",
      "command": "npx my-runner run {files}"
    }
  ]
}
```

- `pattern` is matched against the selected path with the same
  `fnmatch.fnmatchcase` semantics as a group's `paths` (a `**/` pattern needs a
  directory segment, so `tests/**/*.test.ts` does not match
  `tests/top.test.ts`). **Declaration order is precedence:** the earliest
  matching entry wins and each file is routed exactly once.
- `command` must contain `{files}`, which is replaced by the matched paths
  **sorted** and individually **shell-quoted**; each matched entry contributes
  one command, in declaration order, and an unmatched file keeps its
  convention command.
- Group precedence: declared group `commands` stay first, then the file-level
  commands, de-duplicated, so a group command identical to a declared command
  is emitted once.
- Fail closed: a malformed `fileCommands` value (not a list, a non-object
  entry, a blank `pattern`/`command`, or a `command` without `{files}`) raises
  `SkillExtensionError` naming `extension.json` instead of routing partially;
  a matched selectable file that yields no runnable command falls back to the
  full suite with a specific reason rather than being silently skipped.

```bash
python3 $(skill_path test)/scripts/run_tests.py --type unit --json   # fast feedback
python3 $(skill_path test)/scripts/run_tests.py --type full --json   # release evidence
```

### 1b. Caching, concurrency and evidence

Runs are cached per repo (git state + **2-hour TTL**); failed runs use a short
5-minute TTL so transient infra failures are not re-served. A hang/abort (exit
`124`, signal kill, or no parsable result) **preserves the prior green entry**,
recording `abort.json` and a `green_preserved_after_abort` notice; a red
verdict, changed tree or expired TTL still executes fresh. The cache never
serves a verdict for a git state it could not fingerprint. A tree-bound gate
run (finish/pre-push) keys each resolved command on its own **input closure**
(test files, transitively imported sources and config/lock files), so an edit
outside a command's closure leaves its cached verdict valid; an unresolvable
path, a new directory or an unknown command fails closed and invalidates every
command. Every gate reports which commands executed and which were served
cached. The release gate is the named true-full-suite backstop (`--no-cache`
per release).

**Evidence runs must bypass the cache (`--no-cache`).** A cache hit executed
nothing for the tree in front of you; any run consumed as evidence (a RED
witness, or the green full-suite run an audit / finish gate / pre-push gate
relies on) must execute fresh:

```bash
python3 $(skill_path test)/scripts/run_tests.py --scope changed --no-cache --json
python3 $(skill_path test)/scripts/run_tests.py --scope full --no-cache --json
```

**Concurrency lanes.** Executions are bounded host-wide in two independent
lanes so a short partial run never queues behind a long full suite:

| Lane | Used by | Ceiling (default) |
|---|---|---|
| `full` | whole-suite (`--scope full`, `--type full`) | `TEST_MAX_CONCURRENCY` (`6`) |
| `fast` | partial (`--scope changed`, `--type unit`/`smoke`/`group:*`) | `TEST_MAX_CONCURRENCY_FAST` (`4`) |

Both use `TEST_LOCK_TIMEOUT` (600 s) as their bounded wait. Results report
`slot_lane` plus `slot_wait_seconds` (queue time) **separately** from
`elapsed_seconds` (execution), so a queue-delayed run is never mistaken for a
slow suite. Ceilings: [docs/dev/test-ceiling-validation.json](../../docs/dev/test-ceiling-validation.json).

**CPU availability gate.** Before a slot is acquired, an actual execution
waits until host CPU usage drops below `TEST_CPU_THRESHOLD` (default 80%), so
a queued run never holds a slot while idle-waiting and a herd of concurrent
agents cannot saturate the host (SA-0MXIV59PR008683O). The wait is bounded by
`TEST_CPU_WAIT_TIMEOUT` (default 1800 s) and fails with a clear
`test cpu wait timed out:` notice on expiry — a permanently-busy host is
reported, never waited on forever. While waiting, a heartbeat line
`Waiting for CPU availability to run tests (x minutes)` is emitted every
60 s. Cache hits bypass the gate, exactly like the semaphore. Shared helper:
[`wait_for_cpu.py`](../shared/wait_for_cpu.py) (injectable sampler; a broken
sampler fails open rather than blocking runs).

Query a cached run without executing:

```bash
python3 $(skill_path test)/scripts/run_tests.py --summary --suite all                  # summary lines
python3 $(skill_path test)/scripts/run_tests.py --summary --summary-grep "failed"      # read-only grep
python3 $(skill_path test)/scripts/run_tests.py --force                                # fresh run
```

**Scope-aware execution.** `--scope changed` selects only the tests affected by
changes since `--target-branch` (default `origin/dev`) via named groups,
convention mapping (pytest, node and vitest/TypeScript `*.test.ts`/`*.spec.ts`),
Python AST import-graph expansion and a static TypeScript import-graph
expansion (over-match preferred). Deleted/non-existent paths are never selected
(a deletion-only change falls back to full). A repo may declare a vitest
wrapper via `vitestCommandTemplate` in `.pi/test-config.json` (a non-blank
string containing `{args}`; it must **not** embed `--project` — the skill
injects it). `full` is the only scope accepted as full-suite evidence; changed
runs use independent cache keys and never populate the full-suite entry.

**Pre-push enforcement** (`.githooks/pre-push`): pushes to
`refs/heads/dev`/`main` run the full suite (`--scope full`) with
`--gate-commit <sha>`, so the gate's subject is the **pushed commit** (a green
entry for any other tree is a miss and cannot satisfy the gate); feature-branch
pushes skip tests (`TEST_SCOPE_SKIP=1` bypasses). The implement finish gate
validates **the full suite once on a gated `dev`/`main` push** (the pre-lock
verdict reuses the gate's tree-bound result; SA-0MXP8JKL6006U6W8) and
**changed scope otherwise** — the dev-push integration gate serves that
verdict, and the ship release gate re-runs the suite on the merged dev→main
tree. Details: [docs/dev/test-skill-reference.md](../../docs/dev/test-skill-reference.md).

### 1c. Live-repo mutation guard (detect-only)

`run_tests.py` snapshots the resolved checkout **before and after** every run
and fails the run (non-zero exit + an actionable diff) when the suite changed
it — so a mutation is never reported green or pushed. It snapshots refs, local
`.git/config` and the working tree (tracked diff + untracked non-ignored
paths); non-git roots are a no-op. Exclusions: refs checked out in registered
agent worktrees under `.worklog/worktrees/` and the `refs/worklog/` namespace.
A path **already dirty at run start** and **clean at run end** was *resolved*
by a concurrent session and is reported as an informational note
(`live_repo_excluded`), never a failure; every other difference fails. The
guard is armed on cache-served runs and for every scope/type.

A second reusable guard, [`live_repo_guard.py`](../shared/live_repo_guard.py),
armed by the repo-root [`conftest.py`](../../conftest.py), names the offending
test on direct pytest runs; it is a no-op under `--collect-only`, xdist workers
and non-git roots, and nested invocations stand down via the
`LIVE_REPO_GUARD_ACTIVE` recursion marker. Details:
[docs/dev/test-isolation.md](../../docs/dev/test-isolation.md) §8.5.

### 2. Triage every failure

For each failure record, invoke the triage helper to create or link a critical
`test-failure` work item (no duplicates):

```bash
python3 $(skill_path triage)/scripts/check_or_create.py '{"test_name":"<test_name>", "stdout_excerpt":"...", "stack_trace":"...", "parent_work_item_id":"<current-id>"}'
```

Items are tagged `test-failure`, priority `critical`, child of the invoking item
when a parent id is provided. No items after triage + green suite → loop ends.

### 3. Evaluate usefulness of each failing test (code-path analysis)

Do **NOT** rely on code comments when deciding whether a test is useful —
analyse what it actually asserts and exercises using the evaluator:

```bash
python3 $(skill_path test)/scripts/evaluate_usefulness.py <test-file> --json
```

The evaluator detects the anti-patterns from the
[Test Writing Guidelines](../shared/test-writing-guidelines.md):
(1) source-code-grep tests, (2) placeholders (`expect(true).toBe(true)`, zero
assertions, TODO bodies), (3) self-referential simulations, (4) duplicate
coverage (already covered via a public API). Verdicts are **conservative**:
`remove` only on a hard anti-pattern; `report-to-user` on uncertainty or
duplicate-coverage heuristics (never auto-remove on uncertainty); `keep` when
no anti-pattern is detected.

### 4. Fix or remove, respecting change authorization

- **Remove** a test only on evaluator `remove` (hard anti-pattern), recording justification in the `test-failure` item.
- **Test-code changes** only in response to a main-codebase change, justifiable from comments + code; otherwise report to the user. Questionable changes require explicit approval.
- **Project-code changes** never without explicit user permission — explain, record justification, obtain approval first.
- Retained tests must carry comments indicating why they are useful.

### 5. Loop until green

After fixing or removing failures, repeat from step 1 until the full suite passes.

### 6. Follow-up wiring item (do not duplicate)

When the loop completes, reference the pre-created follow-up work item wiring
this skill into all code-touching skills and the master AGENTS.md (referenced
instead of duplicated).

Change-authorization policy
---------------------------

| Change type | Allowed when | Requires |
|-------------|--------------|----------|
| Remove useless test | Evaluator `remove` (hard anti-pattern) | Justification comment on the `test-failure` item |
| Test-code change | Response to a main-codebase change; justifiable from comments + code | Comment recording rationale |
| Questionable test change | — | Explicit user approval |
| Project-code change | — | Explicit user permission + justification comment |

Escalation
----------

If the loop cannot reach green without a project-code change or a questionable
test-side change, stop and report: the failing test(s), evaluator verdict and
reasoning, the exact change needed and why, and the triaged `test-failure` ids.

Scripts
-------

- `$(skill_path test)/scripts/run_tests.py` — runs pytest / Node suites in quiet mode, parses failures into triage-compatible records.
- `$(skill_path test)/scripts/evaluate_usefulness.py` — code-path usefulness analysis (`keep` / `remove` / `report-to-user`).
- `$(skill_path triage)/scripts/check_or_create.py` — reused unchanged to create/link critical `test-failure` items.


## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name test --headline "<1-3 sentence headline summary>" --ac "Full test suite executed | run_tests.py --scope full | met" --ac "Failures parsed into triage records | parsed results | met" --ac "Critical failures triaged into work items | wl search/create | met" --ac "Report rendered | final response | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```
