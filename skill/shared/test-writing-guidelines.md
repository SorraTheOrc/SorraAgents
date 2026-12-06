# Test Writing Guidelines — Anti-Patterns and Positive Guidance

> Source: Audit of the Tableau-Card-Engine test suite (344 files) that removed
> 32 low-value test files (~3,500 lines).

## Anti-Patterns to Avoid

### 1. Source-Code-Grep Tests

**What it looks like:** `readFileSync` + `toContain` / string-index assertions
on source files. The test asserts file text, not behaviour.

**Why it's bad:** Breaks on any refactor without detecting regressions; can
match itself.

**Example:** `GymHandPileSpacing.test.ts`, `FeudalismTurnController.reducedMotion`,
`GolfSoundDuplication.test.ts` (~16 files removed).

**Fix:** Assert the *observable behaviour* that the source code is supposed to
produce (e.g. the emitted event, the rendered output, the state transition).

### 2. Placeholder Tests

**What it looks like:** `expect(true).toBe(true)` with `// TODO` comments, or
tests with zero assertions.

**Example:** `GolfAnimator.reducedMotion.test.ts` had 8/8 placeholder tests;
`ui/ReducedMotion.test.ts` had 6 placeholders + 2 empty tests.

**Why it's bad:** They always pass — they give a false sense of coverage.

**Fix:** If the feature is not yet implemented, track the work in a work item
instead of adding a placeholder test.

### 3. Self-Referential Simulations

**What it looks like:** The test re-implements the scene / game logic inside
the test file and asserts against the test's own copy of the logic.

**Example:** `GymHandPileClickToPlay.test.ts` (461 lines) and
`GymSaveLoadScreenshotFilter.test.ts` (imports zero production code).

**Why it's bad:** The test passes even when the real production code diverges
from the simulated copy — it asserts nothing about the actual code.

**Fix:** Import and exercise the real production code. If the production code
is not yet available, create a work item rather than writing a simulation.

### 4. Duplicates of Existing Core Coverage

**What it looks like:** Re-testing the same class or function from a different
import path, wrapping the same assertions under a new test name.

**Example:** `GymAudioFeedback` x2 duplicated core `SoundManager.test.ts`;
`visibility-ownership-runtime` duplicated core `VisibilityOwnership.test.ts`;
`GymReducedMotion` duplicated `SettingsStore.test.ts`.

**Why it's bad:** No new coverage is gained; maintenance burden doubles.

**Fix:** If a behaviour is already tested via a public API, do not add another
test file for it. Enhance the existing test instead.

### 5. Type-Level / Structural-Only Tests

**What it looks like:** Asserting that an object literal `satisfies` an
interface the TypeScript compiler already enforces.

**Example:** `DebugToolsRegistry` x2, `GameEventLogOverlay`, `SessionExportTool`,
`StateInspectorOverlay`.

**Why it's bad:** The compiler checks this at build time; the test adds no
runtime value.

**Fix:** Remove the test. If runtime shape validation is needed, use a proper
runtime schema library (e.g. Zod) and assert against that.

### 6. Zero-Assertion Browser / Scene Tests

**What it looks like:** Booting a scene or browser context but never asserting
anything about the result.

**Example:** `GymTooltipScene.browser.test.ts`.

**Why it's bad:** It exercises the boot path but proves nothing.

**Fix:** Add at least one real assertion (prefer multiple) — e.g. verify a
specific DOM node exists, a state value is correct, an event was emitted.

### 7. Real-Git Tests Without a Sandbox

**What it looks like:** A test helper that shells out to real `git`
(`git init`, `branch -M dev`, `worktree add`, `remote add`, `push`, `config`)
against a `tmp_path` directory without the shared sandbox helper, relying on
`cwd=` alone for isolation.

**Why it's bad:** Git honours repository-overriding environment variables
(`GIT_DIR`, `GIT_WORK_TREE`, `GIT_CONFIG*`) *over* `cwd`. A value leaked into
the process environment is inherited by every `git` subprocess, so an
otherwise-isolated fixture mutates the live checkout. On 2026-09-24 this moved
local `dev` onto fixture commits, created fixture branches, rewrote
`.git/config` (identity, `core.bare`, `core.hooksPath`) and pushed fixture
commits to the real `origin/dev` (SA-0MUG0WFP8008WN63; evidence and
deterministic reproduction in
[docs/dev/test-isolation.md](../../docs/dev/test-isolation.md)).

**Fix:** Route every real-git helper through
[`skill/shared/git_sandbox.py`](../shared/git_sandbox.py). It asserts the target
is outside any git work tree, neutralises the repository overrides, pins a
fixture-local identity, and creates repos/remotes/worktrees under `tmp_path`.

```python
from shared.git_sandbox import commit_all, init_repo, run_git

def _make_repo(tmp_path):
    repo = init_repo(tmp_path / "fixture")          # asserts containment + isolates env
    (repo / "src").mkdir()
    (repo / "src" / "utils.py").write_text("# utils\n")
    commit_all(repo, "initial")
    run_git(repo, ["branch", "origin/dev"], check=True)
    return repo
```

The regression guard fails the suite if a test mutates the live checkout:
see the [test skill](../test/SKILL.md#1c-live-repo-mutation-guard-detect-only)
and [`tests/test_live_repo_mutation_guard.py`](../../tests/test_live_repo_mutation_guard.py).

### 9. Leaking Temp Artefacts

**What it looks like:** A node test harness creates a sandbox tree via
`mkdtempSync(join(tmpdir(), …))` (a fake skill layout, git fixture, webhook
config tree) and never removes it — no `after` hook, no `rmSync`.

**Why it's bad:** `/tmp` here is a tmpfs with a per-user quota. Every
full-suite run leaves thousands of unremoved directories behind; the
accumulation eventually exhausts the quota and a later run fails with an
opaque `Unknown system error -122` (EDQUOT) on whichever test happens to write
next (2026-10-29, SA-0MVTSV5SO008625I and SA-0MVTSV8GO005KZ5V). One exhaustion
typically fails several unrelated node tests in the same run — e.g.
`run-release: --help is side-effect free` and
`run-release: post-release gated on a newly created tag` — because each
failing harness is simply the next one to write.

**Fix:** Route temp-dir creation through the shared helper
[`tests/helpers/temp-dir.mjs`](../../tests/helpers/temp-dir.mjs) —
`makeTempDir(prefix)` registers the directory for removal on process exit and
wraps quota/space failures in an actionable diagnostic. Alternatively, remove
the directory in an `after()` hook:

```js
import { after } from 'node:test';

const dir = mkdtempSync(join(tmpdir(), 'my-harness-'));
after(() => rmSync(dir, { recursive: true, force: true }));
```

### 10. Unmocked Audit / Suite Subprocess Spawns

**What it looks like:** A test exercises the audit's child-audit cascade
(`--audit-children`) or any other path that calls `subprocess.run` to spawn a
real `audit_runner.py issue …` (or `run_tests.py` / pytest) child process,
without mocking that spawn. The test passes a faked `wl` runner but leaves
`subprocess.run` real.

**Why it's bad:** The real child audit runs in the test process tree. On a
cold test cache its F3 auto-execution force-executes the full suite, which
re-runs the same test, which spawns another child audit — an unbounded
cascade (observed 1500s+ and 19–50+ nested processes) that hangs the release
gate. The per-run child cap (`--max-child-audits`) is per-process and cannot
bound the cross-process depth (SA-0MUG47DYG006TV40).

**Fix:** Mock `audit_runner.subprocess.run` so the child spawn is asserted,
not executed — the same pattern as `TestChildPersistFailureFatal`
(`skill/audit/tests/test_audit_runner_launch_context.py`) and
`TestCascadeBoundedRecursionGuard`
(`skill/audit/tests/test_audit_runner_children.py`). The production-side
recursion guard (`_suite_run_in_progress()` / `LIVE_REPO_GUARD_ACTIVE`)
bounds the cascade fail-open, but tests must still mock the spawn so they
never depend on it.

```python
def _fake_subprocess_run(cmd, **kwargs):
    cmd_str = " ".join(cmd)
    if "audit_runner.py" in cmd_str and "issue" in cmd_str:
        triggered.append(cmd_str)  # assert the (mocked) invocation
    return SimpleNamespace(returncode=0, stdout="{}", stderr="")

with mock.patch.object(audit_runner.subprocess, "run",
                       side_effect=_fake_subprocess_run):
    ...
```

### 11. Wall-Clock TTL Windows

**What it looks like:** A test proves expiry by sleeping for a fraction of the
configured TTL — e.g. `ttl_seconds=0.2` with `time.sleep(0.15)` between
enqueues, asserting that the middle entry is still "fresh" while the first has
expired.

**Why it's bad:** The margin between "fresh" and "expired" is the sleep
budget, and real elapsed time is always **sleep + test-harness overhead**
(flock acquisition, directory glob, JSON write). On a loaded host that overhead
passes the margin, the "fresh" entry is legitimately pruned by production code,
and the test fails with a phantom product bug
(`skill/shared/tests/test_queue.py::test_ttl_cleanup_preserves_order`,
SA-0MWMJTL77006JX4N). Long sleeps also inflate the suite runtime.

**Fix:** Inject ages through the API's testing hook instead of waiting. If the
module accepts an explicit timestamp (`PriorityQueue.enqueue(...,
timestamp=...)`), compute ages from `time.monotonic()` so no sleep is needed and
the boundary has seconds of margin, not milliseconds:

```python
now = time.monotonic()
pq = PriorityQueue("unit-ttl-order", ttl_seconds=60.0)
pq.enqueue("old1", Priority.LOW, timestamp=now - 300.0)     # expired
pq.enqueue("new1", Priority.HIGH, timestamp=now - 30.0)    # fresh
```

When no injection hook exists, add one to the production API rather than
sleeping — a TTL that can only be tested by waiting is untestable at its
boundary.

## Positive Guidance

1. **Every test must assert observable behaviour of production code:** input →
   output, state transitions, emitted events.
2. **If a behaviour can be tested via the public API, never inspect source
   text.**
3. **Tests that duplicate an existing core test should be removed, not re-written
   under a new name.**
4. **When a feature is not yet implemented, do NOT add placeholder tests; track
   the work in a work item instead.**
5. **Browser / scene tests must contain at least one real assertion** (prefer
   multiple).
6. **A test file that imports no production code is a smell — delete it.**
7. **Real-git tests use [`skill/shared/git_sandbox.py`](../shared/git_sandbox.py)**;
   never run `git init`/`branch -M`/`worktree add`/`push` directly against a
   `tmp_path` path with only `cwd=` for isolation. The guard in
   [`skill/shared/live_repo_guard.py`](../shared/live_repo_guard.py) (armed by
   the repo-root [`conftest.py`](../../conftest.py)) fails the session if a test
   mutates the checkout. The same `conftest.py` arms
   [`skill/shared/inherited_index_guard.py`](../shared/inherited_index_guard.py),
   which fails the test that stages into an inherited `GIT_INDEX_FILE` — the
   finish gate exports its temporary would-be-commit index, so a raw `git add`
   in a fixture repository would corrupt the gate's evidence
   (SA-0MVWQ4FZ4003S0GE; see
   [docs/dev/test-isolation.md](../../docs/dev/test-isolation.md#97-inherited-git_index_file-fixture-rule-and-per-test-guard-sa-0mvwq4fz4003s0ge)).
8. **Tests that reach the audit child-cascade / suite subprocess must mock
   `audit_runner.subprocess.run`** (see anti-pattern 10) so no real
   `audit_runner.py issue` child is spawned; assert the mocked invocation
   instead.
9. **Harness sandboxes are removed when the test finishes.** Prefer
   [`tests/helpers/temp-dir.mjs`](../../tests/helpers/temp-dir.mjs)
   (`makeTempDir`) so exit-time cleanup is automatic; at minimum delete the
   directory in an `after()` hook. Never leave `mkdtempSync` trees behind
   (anti-pattern 9).
