# Implement skill — implementation reference

Deep implementation-reference detail relocated from `skill/implement/SKILL.md`
(relocation tracked by SA-0MSLK7SAE0032V9K). The SKILL.md is the agent-facing
operational brief; this document preserves the full implementation reference
for maintainers. Workflow semantics are unchanged — every command/flag
documented here is still valid.

> **Tool output:** when this reference tells you to read or search context,
> follow the shared [tool-output budget](../../skill/shared/tool-output-budget.md)
> — `jq` over `cat`, capped searches, ~10 KB per result.

## Project-local extensions and expected-dirty paths (SA-0MUYEV5AO006V0HK)

`implement.py` loads the project-local extension for the `implement` skill via
the shared `load_extension()` helper (`skill/shared/skill_extensions.py`,
contract SA-0MSQ7MQEJ0064ZB0). Discovery is repo-root scoped:
`<project_root>/.pi/skills_extensions/implement/`. An absent extension is a
no-op.

Two components are consumed:

- **Prose hooks.** `phase_start` surfaces `SKILL_PREFIX.md` after the gating
  steps and before the first actionable step; `phase_finish` surfaces
  `SKILL_POSTFIX.md` after the final step. Both are recorded in the JSON
  report (`extension.prefix_prose` / `extension.postfix_prose`) and printed as
a delimited block in human mode.

- **Machine-readable data.** `extension.json` may declare
  `ignoreDirtyPaths`, a list of repository-relative path prefixes (a single
  string is accepted) that are expected to be dirty:

  ```json
  {"ignoreDirtyPaths": [".llm-wiki/"]}
  ```

  - **Materialised into harness worktrees.** The declaration also drives the
    shared worktree bootstrap: `implement.py start` (nested-`node_modules`
    discovery) and both audit worktrees (`materialise_expected_dirty_paths`)
    reproduce the declared expected-dirty link farm from the host checkout
    (symlink-only, after submodule init, fail-open) — see
    [worktree-bootstrap.md](worktree-bootstrap.md).
  - `git_has_dirty_files(status_output, expected_dirty=..., repo_root=...)`
    skips a dirty path matching a declared prefix. It defaults to no
    exemption, so callers that do not opt in keep the original behaviour.
  - `phase_start` passes the project's declaration to the dirty-tree safety
    gate; `_worktree_placement_violation()` and `_child_main_checkout_violation()`
    pass it to the placement gates (via `_main_checkout_offending_paths()` and
    `_git_path_has_changes()`).
  - **Per-surface resolution.** The placement guards resolve the declaration
    for **each scanned surface** — `expected_dirty_paths(<surface root>)` — so
    a linked worktree is classified with *its own*
    `.pi/skills_extensions/implement/extension.json`, not the root repo's list
    (RISE-0MWOIAXAG008HMK3 AC1). A declaration is additive: undeclared dirt in
    the same tree is still reported.
  - **Submodule-aware surfaces.** When a `repo_root` is supplied,
    `git_has_dirty_files`/`_main_checkout_offending_paths` expand a dirty
    submodule (gitlink) entry into its inner `git status` paths, map them to
    outer-relative form and classify those against the same declaration
    (`_dirty_entry_is_change_surface`). A submodule whose only changes are
    expected-dirty paths (e.g. the `core/node_modules` worktree-bootstrap link
    farm) is therefore not a change surface, while a genuine inner edit is
    reported by its inner path. A moved submodule pointer, an unreadable inner
    repo, or a clean-but-unexplained inner tree stays fail-closed
    (RISE-0MWOIAXAG008HMK3 AC2).
  - The declaration cannot relax the `.worklog/` skip, the stash hygiene
    gate, or the build → test → commit order. Any unexpected dirty path still
    stops the workflow.
  - A malformed `extension.json` or a malformed `ignoreDirtyPaths` value
    raises `SkillExtensionError` naming the file; `phase_start` reports the
    failure and resets the work item to `open` instead of silently changing
    the gate. `phase_finish` treats a malformed extension as best-effort for
    the postfix hook (already-successful pushes are never failed by prose).

## Key-Files-aware dirty-tree gate (SA-0MV0NSOGE000OSMR)

`phase_start` defers its dirty-tree safety gate until after it has fetched the
work item, so the relevance of a dirty **main checkout** can be judged against
the description's Key Files section.

- `classify_dirty_tree_relevance(status_output, description, expected_dirty=...)`
  parses the Key Files section (any of `## Key Files`, `## Key Files
  (predicted)` or `**Key Files:**`) and compares each dirty path against it.
- A dirty path is treated as **relevant** when it equals, is a directory-prefix
  ancestor/descendant of, or shares a basename with any Key Files entry
  (`dirty_file_matches_key_files`). Matching errs toward relevant.
- When the checkout is dirty and **no** dirty file is relevant, `phase_start`
  proceeds, creates the worktree from `HEAD`, leaves the dirty files untouched,
  records the decision and the exact paths in a work-item comment, and reports
  `dirty_worktree: false` plus `dirty_worktree_left_behind` and
  `left_behind_kind` (`untracked`, `tracked`, `mixed` or `clean`), with a
  WARNING naming each left-behind path.
- **Untracked-only** debris (every dirty path is `??`) always proceeds, with or
  without a `## Key Files` section: an untracked path is never carried into the
  worktree created from `HEAD`, so it is not an isolation risk
  (`untracked_only: true`, `left_behind_kind: "untracked"`). Tracked
  modifications — or a mix containing a tracked modification — keep the
  conservative gate below.
- When any **tracked** dirty file is relevant — or the description has **no**
  Key Files section and the dirt is not untracked-only, so relevance cannot be
  judged — the gate keeps the original abort-and-ask behaviour
  (`dirty_worktree: true`, exit code 2, status reset to `open`).
- The gate is **skipped entirely** when `phase_start` is invoked from inside a
  linked worktree (detected by `_current_checkout_is_linked_worktree()`), e.g.
  resuming a driven child: the dirty files there are the agent's own
  in-progress work.
- No stash, commit, or revert is ever performed on the dirty files.

## Verifiable acceptance criteria and red-first evidence (SA-0MY1K5AP50053DHL)

Implementation targets the **observable behaviour** each acceptance criterion
describes, not the literal presence of a file or symbol:

- **Key Files are hints, not criteria.** Touching a listed Key File never
  satisfies a behavioural AC by itself, and an untouched listed file is not a
  gap when the behaviour is delivered and evidenced elsewhere in scope.
- **Red-first/test-first evidence is a comment.** After writing a failing test
  first, record the evidence that it failed before the implementation as a
  work-item comment (e.g. `Red-first evidence: <test> failed at <commit>`). Do
  not add a "test fails before implementation" acceptance criterion: it is
  unobservable after the implementation lands and audits reject it as a literal
  partial. See the [plan reference](plan-skill-reference.md#verifiable-acceptance-criteria-sa-0my1k5ap50053dhl).
- **Lint before finishing.** Run the advisory, read-only lint to flag
  `bare-path`, `retired-symbol` and `red-first` AC rows:

  ```bash
  python3 skill/shared/ac_verifiability.py --work-item-id <id> --json
  ```

  Findings are advisory (exit 0 unless `--fail-on-findings`); reword flagged
  rows to observable outcomes before `finish`. The audit verdict guidance
  treats an unchanged listed Key File as no evidence of a partial behavioural
  criterion (`_KEY_FILE_EVIDENCE_RULE` in `skill/audit/scripts/audit_runner.py`).

## Why driven child sessions run with extensions disabled (SA-0MUY9PYBD009Y7J5)

The ``implement.py drive`` child spawner (``_default_session_spawner``) builds
its command as:

```
pi -p "/skill:implement <child-id>" [--provider <provider> --model <model>] --approve --no-extensions [--verbose]
```

The `[--provider <provider> --model <model>]` fragment carries the model
`drive` resolved before spawning (see *Drive model resolution and fast fail*);
it is absent only for a direct/manual caller that supplied no pair.

``--no-extensions`` is **load-bearing**, not cosmetic. Without it, a driven
child's captured stderr can be flooded with repeated Pi-internal errors:

```
Extension error (<boundary>): turn_end could not resolve the persisted assistant entry ID
```

### Root cause (Pi core, not fixed from this repo)

``AgentSession._dispatchTurnEndBoundary`` (``@earendil-works/pi-coding-agent``,
``dist/core/agent-session.js``) resolves the finishing assistant message to a
persisted session entry via ``_findPersistedMessageEntryId``. When that returns
``undefined`` **and** ``ExtensionRunner.hasHandlers("turn_end")`` is true, it
emits the error and returns ``false`` (non-fatal). The identity mismatch is a
Pi-core bug; SorraAgents cannot patch it, and ``npm view
@earendil-works/pi-coding-agent version`` reports the installed ``1.0.4`` as
also the latest release, so no fixed version is available to upgrade to.

### Why guarding a single handler is not enough

``hasHandlers("turn_end")`` (``dist/core/extensions/runner.js:520``) is
**global across all loaded extensions**. Two installed extensions register a
``turn_end`` handler:

- SorraAgents ``pi-client/proxy-sse-signals/index.ts:48``
- ContextHub ``packages/tui/extensions/Worklog/lib/recovery/register-recovery.ts:94``

So removing or guarding the ``proxy-sse-signals`` handler alone cannot silence
the error. ``proxy-sse-signals`` is **intentionally left unchanged** — it
remains functional in interactive sessions (its SSE signal markers and
status-clearing behaviour must stay intact, SA-0MSHAKSEA001LQ6T / SA-0MUJASR2K0012DYS).
The only reliable SorraAgents-side lever is to stop loading extensions in the
headless driven child process entirely.

### Precedent

``skill/audit/scripts/audit_runner.py`` already runs every headless ``pi`` call
with ``--no-extensions`` for the same class of problem (stale ``ExtensionContext``
callbacks crashing the process after a session replacement, SA-0MUEIOGT2005IR7F;
see the Isolation note in ``skill/audit/SKILL.md``). This change mirrors that
accepted precedent for driven child sessions.

### Recorded reproduction

Recorded before the fix (``tce-main-street`` epic ``MS-0MUXW90YE009L4DQ``, child
``MS-0MUXWGT7G009THBO``): a single driven child emitted **191** identical
boundary-error lines and nothing else — ``/tmp/child1-session.log`` was exactly
191 lines, all boundary errors — so ``implement.py drive``'s captured
subprocess output was useless for progress/failure diagnosis. The same noise
was the only content in a timed-out child's failure reason in ``AI_Hell``
(``.worklog/logs/drive-AH-0MUX6S20F002GHPF.log``), and the ``tce-main-street``
epic had to abandon ``drive`` for a manual per-child workaround.

After the fix, ``drive`` constructs the child command with ``--no-extensions``,
so ``--no-extensions`` disables extension discovery entirely — no extension
loads, ``hasHandlers("turn_end")`` is ``false``, and the code path that emits
the boundary error is never entered. Because the underlying Pi-core identity
mismatch is intermittent (it depends on a message not resolving to a persisted
entry, e.g. after a session replacement), the regression guard is the
deterministic command-construction unit test rather than an e2e assertion:

```bash
pytest -q skill/implement/tests/test_drive_child_session.py
```

### Scope limits

- No Pi-core patching (``node_modules`` is out of scope).
- No change to the ContextHub ``Worklog`` extension (different repository).
- No upstream issue filed (producer decision, Q2-B); the root cause is
documented locally only.
- ``--no-extensions`` also excludes the ContextHub ``Worklog`` recovery
extension from driven children, removing its provider-error auto-retry/notify
path. This is accepted because driven children are headless, the same exclusion
is already accepted for audit calls, and the implement skill manages its own
loop. Since WL-0MWTZEDWG008YMGQ the drive layer replaces that lost retry for
the transient ``Provider finish_reason: error`` stop (see below).

### The lost provider-error retry is replaced at the drive layer (WL-0MWTZEDWG008YMGQ)

``--no-extensions`` removes a retry the child would otherwise get. In an
interactive session the ContextHub ``Worklog`` recovery extension classifies a
mid-stream ``finish_reason: "error"`` as a retryable ``SERVER_ERROR`` and
retries it (WL-0MUQO8AEE003G1Z2). A driven child never loads that extension,
so a transient provider reply reaches Pi core, which treats an error stop
reason as a **fatal turn** and exits the session non-zero. Nothing in the
child retries or degrades — the session simply dies.

The mechanism, end to end:

1. ``_default_session_spawner`` runs
   ``pi -p "/skill:implement <child-id>" [--provider <provider> --model
   <model>] --approve --no-extensions``.
2. ``--no-extensions`` disables extension discovery, so the recovery
   extension is not loaded.
3. Pi's ``mapStopReason`` (``openai-completions``) maps
   ``finish_reason: "error"`` to the literal ``Provider finish_reason: error``
   and ``stopReason: "error"``; the agent loop throws and the turn ends
   fatally.
4. The session exits non-zero; ``_default_session_spawner`` reports the
   stderr tail as the spawn reason.
5. Before this change ``classify_spawn_failure`` classified that reason
   ``unknown``, so the drive chain hard-stopped and the operator had to
   re-run ``implement.py drive`` by hand.

Since this change, ``SPAWN_INFRA_REASONS`` carries the exact provider-stream
fragment ``finish_reason: error``, so ``classify_spawn_failure`` reports
``infrastructure`` and ``phase_drive`` re-spawns the **same** child in the
**same** worktree on the shared ``--infra-retry-limit`` budget (exponential
backoff, durable child comment). The classification is deliberately narrow:

- It matches the full ``finish_reason: error`` signature, never the bare word
  ``error`` or the other ``finish_reason`` values (``content_filter``,
  ``length``, ``network_error``), so a genuine defect — a traceback, a red
  gate, a timeout — still classifies ``unknown`` and hard-stops.
- ``Provider`` is Pi's fixed literal prefix, not a provider name, so the
  classifier does not fabricate a provider (``provider`` is ``None``); the
  remedy names the Local Proxy and the model it serves instead.
- The ``timed out`` precedence is unchanged: a timeout that happens to echo
  provider text stays ``unknown``.

**Layering (deliberate, not a double retry).** The recovery extension retries
the reason for *interactive* sessions; the drive classifier retries it for
``--no-extensions`` *children*. A single session only ever runs one of the two
layers, so the retries cannot compound.

### Recovery-cost measurement (WL-0MWTZEDWG008YMGQ AC4)

Measured before/after on the same 7-child epic (``WL-0MWTAD1KM0081UUD``) and
pinned by a deterministic harness (``TestDriveRetriesProviderStreamFailure`` in
``skill/implement/tests/test_drive_sibling_worktree_stray.py``):

| Scenario | Before | After |
|---|---|---|
| One transient reply, 7-child epic | 1 hard-stopped spawn → operator re-runs ``implement.py drive`` (measured: 25+ manual re-runs over ~5.3 h; one child needed 20 consecutive failed spawns) | 1 extra bounded re-spawn in the same worktree; the epic proceeds in the same ``drive`` invocation |
| Persistent provider failure | n/a (hard-stop on the first reply) | consumes ``--infra-retry-limit`` (default 5) with backoff, then hard-stops naming the proxy/model — still bounded |
| Genuine defect (traceback/red gate) | 1 spawn, hard-stop | 1 spawn, hard-stop (unchanged — fail-safe floor) |
| Unresolvable child-session model (`MunitoAI/*` matching no servable model) | 5 identical spawns, whole infra budget spent | 0 spawns: refused before the child loop, no infra retry consumed |

**A model that cannot resolve is never retried** (SA-0MWOVCA0Z006RPIP). The
classification above still labels a `No models match pattern` spawn failure
`infrastructure`, but since the pre-spawn resolution landed `phase_drive`
never reaches that classifier for this defect: the pattern is validated
against `pi --list-models` first and an unresolvable one stops the chain
**before** the retry loop is entered. Contrast a transient
``Provider finish_reason: error`` (still retryable, and still charged to the
bounded infra budget): that reply may clear on a second attempt, whereas an
unservable `enabledModels` pattern resolves only when the configuration
changes. See *Model resolution fails fast* for the operator's two fixes.

The harness is deterministic: an injected spawner fails ``k`` times with
``Provider finish_reason: error`` then succeeds, and the test asserts
``k + 1`` spawns in the same worktree with ``k`` ``infra-retry`` entries. A
genuine defect in the same harness costs exactly one spawn and never touches
the infra budget.

## Headless-safe extension allow-list and local preference (SA-0MXXZO5Y200553MX; docs SA-0MXXZOL01007K5BL)

``--no-extensions`` disables extension *discovery* only — a repeatable
``-e <path>`` still loads a named extension explicitly. The headless runners
therefore carry a small, curated **allow-list** of headless-safe extensions
instead of running bare, so a driven child or audit call can transmit its
local preference without re-enabling discovery (and without reintroducing
the ``turn_end`` boundary crash documented above). The single shared
definition lives in ``skill/shared/headless_extensions.py``; the
ContextHub-side contract and the rollout notes are in
[docs/dev/local-preference-rollout.md](local-preference-rollout.md).

### What loads where

| Runner | Explicit ``-e`` flags |
|---|---|
| Driven child (``_default_session_spawner``, ``_pane_session_spawner``, the plan child) | the bundled worktree-confinement extension (driven children only) **plus** the resolved ContextHub ``local-preference`` extension |
| Audit calls (``audit_runner.py::_call_pi``) | the resolved ContextHub ``local-preference`` extension only |

The allow-list entry resolves through ``HERDR_CONTEXTHUB_ROOT`` — the
environment variable naming the ContextHub checkout that carries
``packages/tui/extensions/local-preference/index.ts`` (the ``HERDR_BIN_PATH``
precedent: an env override, never a host-dependent sibling-checkout guess).
Everything is **fail-open**: when the variable is unset, or the declared
checkout lacks the extension file, the ``-e`` pair is skipped (logged) and
the caller's ``--no-extensions`` isolation flags are preserved either way —
a missing checkout is never a hard failure.

**Forbidden modules:** a module that registers a ``turn_end`` handler (the
ContextHub ``Worklog`` recovery/leaked-tool-call extensions,
``proxy-sse-signals``) must never ride a headless child's ``-e`` flags;
``FORBIDDEN_HEADLESS_EXTENSION_MARKERS`` names them for regression guards.

### HERDR_LOCAL_PREFERENCE propagation

The ContextHub ``local-preference`` extension reads
``HERDR_LOCAL_PREFERENCE`` (``local-preferred`` | ``remote-ok``) on every
provider request and injects ``X-Local-Preference`` accordingly. The knob
reaches children through the deliberate paths only:

- **Pane children:** ``HERDR_LOCAL_PREFERENCE`` is one of
  ``PANE_CHILD_ENV_KEYS`` — without it ``pane split --env`` could never
  forward the preference and the allow-list extension would send no header.
- **Headless children:** ``_child_session_env`` inherits the driving
  environment (only ``PI_SESSION_ID``/``PI_SESSION_FILE`` are scrubbed), so
  the knob rides through unchanged.
- **Audit calls:** ``_call_pi`` inherits the runner's environment.

An unset knob stays unset (fail-open: no header, proxy default
``remote-ok``); an empty value is never injected; the retired
``local-only`` value is treated exactly like an absent knob (ContextHub
contract — no header, no route-log line).

### Expected behaviour: local-preferred versus remote-ok runs

- **``HERDR_LOCAL_PREFERENCE=local-preferred``** — every proxied request
  carries ``X-Local-Preference: local-preferred``; the proxy logs
  ``local_preference_resolved preference=local-preferred ... session=<pi
  session id>`` per request, and the extension appends the route line
  (``{ at, sessionId, preference, route, ... }``) to
  ``<cwd>/.worklog/local-route.log``. On local slot contention the bounded
  admission wait (below) defers the request instead of letting the turn fail
  with a 429.
- **Unset (or ``remote-ok``)** — no header (or ``remote-ok``), the proxy
  treats the session as ``remote-ok``/default, no admission wait occurs and
  the request path is byte-identical to a headerless session.

### Admission-wait budget accounting

The extension's per-request ``before_provider_request`` admission wait is
bounded by ``HERDR_LOCAL_ADMISSION_MAX_WAIT_S`` (default **300 s**;
``resolve_admission_max_wait_seconds`` mirrors the ContextHub knob and
falls back to the default, with a warning, on an unset/invalid/
non-positive value). Runners keep their stall/timeout budgets above that
bound so an admission wait is never misdiagnosed as a stall:

- **Driven children:** the default child budget
  (``DEFAULT_CHILD_SESSION_TIMEOUT``, 3,600 s) subsumes the bound many times
  over, so no extra slack is added. A custom ``IMPLEMENT_DRIVE_CHILD_TIMEOUT``
  **below** the admission bound logs a warning (never clamped) — such a child
  may be killed while deferring a local refusal.
- **Audit calls:** when the allow-list extension is actually loaded, the
  stall-abort threshold is floored to the admission bound; the per-call
  budgets (1,080 s parent/child screens, 2,400 s deep calls) already subsume
  it. With no extension loaded the operator's stall threshold is honoured
  untouched. The wait also removes the 429 provider error the retry budget
  would otherwise consume attempts on.

### Tests

``tests/test_headless_extensions.py`` (resolution, fail-open on every miss,
the ``-e`` argv pair, the admission bound), ``tests/test_implement_drive.py``
(the knob in the pane allow-list, headless propagation, every child env
path) and ``tests/test_audit_runner_core.py`` (the audit ``-e`` pair, the
stall floor) pin the contract hermetically;
``skill/implement/tests/test_drive_child_session.py`` covers the spawner
argv including the allow-list pair. No live Herdr or proxy is needed.

## Drive model resolution and fast fail (SA-0MWOVCA0Z006RPIP)

A driven child used to resolve its own model from the ambient Pi
configuration. When that configuration offers no servable model — the
recorded case is the `MunitoAI/*` glob in `enabledModels` while
`MUNITOAI_API_KEY` is absent — Pi warns `No models match pattern
"MunitoAI/*"`, selects the literal model `*` and exits `1` with a
`404 model_not_found`. `classify_spawn_failure` correctly labels that
`infrastructure`, so `phase_drive` retried it on the infra budget: five
identical spawns and minutes of wall clock for a pattern that can never
resolve.

Since this change `phase_drive` resolves the child-session model **once,
before the child loop** (before any lock or spawn work), validates it against
the available-model catalogue and refuses to spawn when it cannot resolve it.
The refusal is immediate: no session is spawned, `infra_retries` stays
empty and `sessions_spawned` is `0`.

### Resolution precedence

The resolution order is (`_drive_model_candidates`):

1. `IMPLEMENT_DRIVE_PROVIDER` + `IMPLEMENT_DRIVE_MODEL` — an **explicit
   pin**. Both must be supplied **together** (a half-set pair is an
   actionable error naming the unset variable) and, when fully set, the pin
   is **terminal**: it is the only candidate attempted. It is either honoured
   (matches exactly one concrete catalogue model) or refused; it never falls
   through to `PI_PROVIDER`/`PI_MODEL` or the settings default. A typo or an
   unservable pattern therefore surfaces immediately instead of silently
   running the children on a different model.
2. Only when no explicit pin is set: the driver's own
   `PI_PROVIDER`/`PI_MODEL` — a **fallback source**, not a pin. An ambient
   half-set pair is skipped (it is inherited context, not a deliberate
   override) and an unresolvable ambient pattern still falls through.
3. Only when no explicit pin is set: Pi settings
   `defaultProvider`/`defaultModel` — also a fallback source. The project
   `.pi/settings.json` in the directory `drive` runs in wins over the global
   Pi config (`PI_CODING_AGENT_DIR` when set, else `~/.pi/agent`).
4. Fail closed. There is no fallback to "whatever Pi picks".

### The exactly-one-concrete-match rule

The catalogue is the single `pi --list-models` call per invocation
(`_resolve_drive_model`), parsed by the pure
`_parse_model_catalogue` (stdout only: the `No models match pattern`
warning goes to stderr and is never a catalogue row; the header, blank lines
and malformed rows are dropped; a provider whose display name contains a
space, `Local Proxy`, survives whole).

A candidate resolves only when it maps to **exactly one** concrete catalogue
entry (`fnmatch`, `_resolve_child_session_model`). A glob such as
`MunitoAI/*` that matches two models, or a pattern that matches none, is
unresolvable — a literal wildcard is never forwarded to `pi`. The resolved
value is always the concrete `provider/model` pair.

A catalogue that cannot be fetched or parsed (non-zero exit, the
`MODEL_CATALOGUE_TIMEOUT` bound, missing executable) fails closed rather
than spawning on an unvalidated model. A **missing** Pi executable is the one
exception: pre-validation is skipped and the spawner keeps its pre-existing
manual-instruction failure, so the operator sees the `No Pi executable`
remedy they already know.

### The refusal

`report["message"]` names the unresolvable pattern, the precedence source it
came from and every available provider, plus the remedy (set
`IMPLEMENT_DRIVE_PROVIDER`/`IMPLEMENT_DRIVE_MODEL` to a concrete pair, or fix
the Pi settings default); the settings-side fix can be to remove an
unservable `enabledModels` pattern (SA-0MWL5AL4B004X0FN). `--json` carries
the whole attempt under
`model_resolution` (`resolved`, `source`, `pattern`, `error`,
`available_providers`, and `skipped` when pre-validation deferred to the
spawner), and `children_driven` stays empty — no child is recorded as
spawned.

### Spawner argv

The resolved pair is passed explicitly on **both** transports, never left to
the child to re-resolve from ambient configuration:

```bash
# headless (default)
pi -p "/skill:implement <child>" --provider <provider> --model <model> --approve --no-extensions

# pane (opt-in, Herdr)
herdr agent start drive-<child> --kind pi --pane <id> -- --provider <provider> --model <model> --approve --no-extensions
```

`_provider_model_argv` is the single authority for that fragment, so the two
shapes cannot drift in position or spelling. A glob is **never** forwarded
literally: `MunitoAI/*` (or any other ambiguous/unmatched pattern) is refused
before a spawner runs, and the forwarded value is always the catalogue's
concrete model id. A model id that itself contains a slash survives whole —
only the provider/model boundary splits — and a provider whose display name
contains a space (`Local Proxy`) is passed intact. The pair is authority in
argv only; it never rides the child environment, so `PANE_CHILD_ENV_KEYS`
stays unchanged.

### Scope boundaries

- `classify_spawn_failure`, `SPAWN_INFRA_REASONS` and the infra-retry
  budget keep their current semantics: the fail-fast path stops the chain
  *before* the retry loop is ever entered, so a spawn that fails for an
  unrelated reason still follows today's classification and retry rules.
- The resolved pair is authority in **argv only** when a spawner consumes it;
  it never travels through the child environment, so `PANE_CHILD_ENV_KEYS`
  is unchanged (no credential or model material in a pane's `--env`).
- A run whose transport is injected (`spawn_session`/`pane_client`) owns
  its own model and is not pre-validated; that seam exists so the drive test
  harnesses never shell out to `pi` or read the host's Pi configuration.

## Why drive reconciles terminal children after a session timeout (SA-0MVHXWLPG007OQVN)

A driven child session is bounded by `--child-timeout` (default 3600 s). That
bound is **not a verdict**: a child can commit, push to `dev` and reach a
terminal work-item state moments before the session is killed. Until
SA-0MVHXWLPG007OQVN `phase_drive` treated every `subprocess.TimeoutExpired`
from `_default_session_spawner` as a hard child failure, so `drive` reported
`success: false` / `failed_child` for children that were already done.

### Recorded production evidence

In the ContextHub epic `WL-0MVGEB3IP002V8IB` (three children) each child
session was killed at its per-child timeout (3600 s / 7200 s / 10800 s)
**after** the child had committed and pushed to `dev`, yet `drive` reported:

```
"result": "failed",
"reason": "Child session for WL-0MVGU4S58003IRXV timed out after 3600s."
```

Two children had verifiably reached a terminal state; the third had pushed
its work but was killed between the push and the final `StatusLifecycle`
update (left stranded `in-progress`, finalised manually afterwards).

### Classification rules

After a **failed** spawn (timeout **or** non-zero exit) `phase_drive` calls
`_reconcile_spawn_failure`, which re-fetches the child (read-only `wl show`)
and classifies it:

| Condition | Outcome |
|---|---|
| status `completed` / `done` / `in_review`, stage `in_review`, or soft-deleted | **terminal** — entry `result: "completed-late"`, the chain continues |
| status `open` / `blocked` / `in_progress`, or the fetch fails | **not terminal** — the pre-existing hard failure (`result: "failed"`, `failed_child`, chain stops) |

Reconciliation runs **only on the failure path** — a successful spawn never
pays the extra `wl show` (risk R1 in the intake). An unreadable child state
fails closed: no crash, no silent success.

### Report fields

Spawn-failure entries carry, alongside the existing `id` / `attempt` /
`result` / `reason`:

- `timed_out` (bool) and `timeout_seconds` (int | null)
- `terminal` (bool), `terminal_status`, `terminal_stage`
- `stranded` (bool) and `commit_evidence` when the child's work is already on
  the parent branch

`report["completed_late"]` counts completed-late children; the summary
`message` states how many completed late whenever the parent advanced after a
timeout. The human rendering uses a distinct `🕓` icon for `completed-late`
(never the `✅` success icon), `🛠` for `finalised`, and prints a
`timed out after Ns; terminal (status=…, stage=…)` evidence line. All
additions are additive: the existing keys (`success`, `parent_advanced`,
`sessions_spawned`, `children_driven`, `message`) keep their meaning and types.

### Stranded children (detection and opt-in finalisation)

A **stranded** child is the `WL-0MVGUA9EY003XFAD` shape: the session pushed to
`dev` but was killed before the final terminal update, leaving the item
`in-progress` and blocking `wl next`.

- **Detection (default, read-only).** `_detect_stranded_child` looks for a
  commit referencing the child id on `origin/dev` (then local `dev`) via a
  bounded `git log --grep` (30 s, no network fetch). Matches are reported in
  `report["stranded_children"]` (`id`, `status`, `stage`, `commit`,
  `evidence`, `reason`), the entry is marked `stranded`, and exactly **one**
  worklog comment per drive invocation names the items and how to finalise
  them. No lifecycle mutation and no worktree mutation happens.
- **Graceful degradation.** A missing/unreadable worktree, a git error, or a
  repository without the remote-tracking ref degrades to “unknown”
  (`stranded: false`) without crashing and without false positives.
- **Opt-in finalisation (`--finalise-stranded`).** When the pushed commit is
  verified, the item is still `in-progress`, no other agent holds it
  (non-empty `assignee`), and the child worktree holds **no uncommitted
  work**, `_finalise_stranded_child` sets `completed`/`in_review` through
  `StatusLifecycle.update_status` and comments the evidence on the child. The
  entry becomes `result: "finalised"`, the child is listed in
  `report["finalised_children"]`, and the chain continues. Any gate failing
  falls back to the read-only diagnostic.

### Tests

```bash
pytest -q tests/test_implement_drive.py
```

`TestTimeoutReconciliation`, `TestSpawnFailureReconciliation`,
`TestTimeoutOutcomeEvidence`, `TestStrandedChildren` and
`TestFinaliseStrandedChildren` cover the reconciliation, evidence, stranded
and finalisation paths hermetically (injected spawner, per-child `wl_show`
fake, injected commit-evidence provider, recording mutation fake).

### Scope limits

- The per-child timeout mechanism itself is unchanged (the defect was the
  consequence handling, not the bound).
- Session-per-child isolation and per-child worktree semantics are unchanged.
- No fetch/network in the evidence path; a stale `origin/dev` ref is accepted
  evidence on the failure path.

## Pre-spawn re-validation: never spawn a session that can only no-op (SA-0MWFJSCPT005BO2R)

`phase_parent` decides the next startable child in a **subprocess**, so the
`next_child` it reports is already stale when `phase_drive` acts on it. Until
SA-0MWFJSCPT005BO2R the driver spawned a fresh session for whatever the report
named, so a child that had been finished concurrently, sent back to `blocked`
by a producer, or left at `stage: in_review` still consumed a child-session
slot: the session loaded the skill, found nothing to do and exited.

### Recorded evidence (AI_Hell, 2026-11-13)

The parent epic's drive chain (SA-0MWFJRWN00084FE1, comment
SA-C0MWFJT68N001G1DR) recorded **9 of 36** implement sessions with three
messages and ~50 s wall-clock each. Inspecting those session logs
(`~/.pi/agent/sessions/…-wl-AH-0MWEZZ9TE001577J-…`) shows one shape: system +
user (the skill body) + an **empty assistant message** with
`stopReason: "error"`, `errorMessage: "Provider finish_reason: error"` and zero
tokens. The `pi -p` process exited 0, so `_default_session_spawner` reported
success and the loop re-spawned the same child (bounded by
`max_child_sessions`) until a provider turn succeeded.

The recorded no-ops were therefore driven by a **provider first-turn error**,
not by a stale child state — no state check can predict that, and it stays an
infrastructure concern (out of scope here). The re-validation below closes the
driver-controlled no-op class instead: a stale parent report can no longer
spend a session slot on a child that is terminal or still blocked.

### Verdict rules

`_revalidate_child_startable(child_id, children)` re-fetches the reported
child (read-only `wl show`) immediately before the spawn and classifies it:

| Re-fetched state | Verdict | Session |
|---|---|---|
| terminal status (`_is_terminal_child`: `completed`/`done`/`in_review`/`deleted`, or soft-deleted) | `skip-terminal` | **none** |
| `stage: in_review` — stage-only terminality, the same rule the spawn-failure reconciliation uses | `skip-terminal` | **none** |
| `blocked` whose outbound edges are not all terminal (or unvalidated) | `skip-blocked` + `blocking_ids` | **none** |
| `blocked` whose outbound edges are all terminal (a stale block) | `implement` + `stale_block_ids` | spawned |
| `open` / `in-progress` (a resume) | `implement` | spawned |
| unreadable (empty fetch) | `implement` — **fail open** | spawned |

- **Held children are not probed here.** The per-child lock acquired
  immediately before the spawn is the authoritative check (it also recognises
  the driver's own token-based re-entry), so the `skipped-held` verdict — and
  its race — stays in one place.
- **A skip is a soft wait.** `success: true`, `parent_advanced: false`, no
  `failed_child`; the loop re-runs `parent` so the next child can start. A
  parent report that keeps offering the same non-startable child stops the
  chain (the message says it keeps offering the child and that the loop was
  stopped), so the skip can never spin.
- **Report surface.** Every verdict is recorded in
  `report["revalidated_children"]` (`id`, `startable`, `action`, `status`,
  `stage`, `reason`, plus `blocking_ids` / `stale_block_ids` / `unvalidated`
  for a blocked child). A blocked verdict is also forwarded as
  `blocked_children` / `blocked_child_details`, exactly like the existing
  `skip-blocked` path. The human rendering prints
  `⏭ <id> (skipped, no session): <reason>` instead of a session result.

> **Scope note (SA-0MX0JBRKG007ZJ8Z).** The `skip-blocked` verdicts above
> apply to **ineligible blockers only**. A blocked child whose blocker passes
> the eligibility gate is auto-implemented instead — for an
> auto-implemented blocker the pre-spawn re-validation re-confirms eligibility
> with the `blocked-auto-implement` verdict. See
> [Auto-implementing blocking work items](#auto-implementing-blocking-work-items-sa-0mx0jbrkg007zj8z).

## Structured operator-action stop on a refused child start (SA-0MX61IYLP007ULP3)

A child `start` that is refused by the dirty-main-checkout guard needs a human
operator, not a code fix. It is therefore reported as a **structured,
machine-readable stop** rather than collapsed into a generic `start_failed` or
`failed_child`, so an automated dispatcher can retry the right thing and a
producer can see what debris to clear.

**Start report (AC1).** Both the pre-claim guard (`_main_checkout_pre_check`)
and the deferred post-claim dirty-tree gate add these fields to a refused
`phase_start` report (`success: false`, `dirty_worktree: true`):

```jsonc
{
  "stop_reason": "operator-action-required",
  "operator_action": {
    "reason": "no Key Files section in the work item description — cannot judge dirty-file relevance",
    "paths": ["src/dirty-main-checkout.ts"],
    "remediation": "Ask the operator how to proceed: commit, stash, revert or abort. Never stash, commit or revert uncommitted changes without explicit permission."
  }
}
```

`paths` carries the offending dirty paths the classifier named
(`relevant_files` when a `## Key Files` section exists, otherwise all
`dirty_files`). `remediation` names the operator's choices — commit, stash,
revert or abort — without performing any of them: the guard stays read-only.

**Parent/drive mapping (AC2/AC3/AC4).** `phase_parent` invokes the child
`start` subprocess with `parse_on_failure=True`, so a non-zero exit whose
stdout is a JSON report (the pre-claim refusal exits `2`) returns the parsed
report instead of the `None` sentinel:

- a parsed report carrying `stop_reason: "operator-action-required"` is
  forwarded as the top-level `stop_reason` / `operator_action` on the parent
  report (and then on the `drive` report). `phase_parent` also records a
  comment on the **parent** epic naming the child, the reason and the
  offending paths, so the reason survives the background log;
- `phase_drive` forwards the structured stop and stops the chain without
  spawning a session or setting `failed_child`;
- a genuine child failure (no parseable report, or a non-operator refusal)
  keeps the existing `start_failed` (parent report) / `failed_child` (drive
  report) shape, so the two are distinguishable in `--json`. All new fields
  are additive; existing consumers that read `success`, `start_failed` or
  `failed_child` keep working.

**Continuation past a non-dependency refusal (SA-0MX61J2I200314BB).** One
refused child `start` does not end the whole chain by itself:

- A refusal whose child gates a (non-terminal) **dependant** stops the chain
  with `stop_reason: "operator-action-required"` and names the dependants in
  `blocking_dependants` — never a silent skip. The dependant check reuses the
  outbound `wl dep list` edges already fetched into `blockers_map`; no new
  dependency-graph code path is added.
- A refusal that is **not** attributable to a dependency edge is recorded as
  a `start-refused` entry (in `children_processed`; also surfaced as
  `refused_children` on the parent and drive reports) and the parent
  continues with the next startable sibling. The refusal is only skipped
  while another child can start: once nothing else is startable the chain
  stops with the structured `stop_reason` / `operator_action`, so the
  refusal is never silently dropped.
- The continuation is bounded: if the same child is refused again in the same
  invocation the chain stops rather than spinning on it.

## Spawn-failure evidence: a child that produced nothing is startable again (SA-0MWGZ8NWP009QD8G)

A child whose session died **before writing anything** (spawn error, provider
failure, non-zero exit, timeout) is left `in-progress` with a worktree that
holds no work: no dirty files and no commits ahead of `dev`. The placement
guard cannot distinguish that child from one whose work landed in the main
checkout or in a sibling worktree — both look identical on disk — so before
SA-0MWGZ8NWP009QD8G the next `drive`/`parent` run attributed **pre-existing,
unrelated** dirt to the failed child and failed the chain closed, naming paths
it had never touched. Recovering needed a manual `implement.py abort`.

### The record

On its non-terminal spawn-failure path `phase_drive` records the failure as
durable evidence: `record_spawn_failure()` writes
`<worktree>/.worklog/spawn-failure.json` with the child id, a UTC timestamp and
the spawner's reason, and marks the `children_driven` entry
`spawn_failure_recorded: true`. The location matters:

- **Under `.worklog/`** — the prefix every dirty-path helper excludes — so the
  record can never be mistaken for work. The child stays *no work*
  (`CHILD_CLEAN`), i.e. re-spawnable, never presentable as finishable.
- **Worktree-local** — it describes *that* worktree's last session and
disappears when the worktree is removed; a missing worktree is never
re-created just to hold a record.

It is written **only** for a child that produced no attributable work of its
own (`_classify_child_worktree` ⇒ `CHILD_CLEAN` / `CHILD_NO_WORK`), so a
session that did work never
excuses a later stray. `phase_start` clears the record (`clear_spawn_failure`)
when the next session begins, because the evidence describes the *previous*
session; recording and clearing are both fail-open — the record is diagnostic
evidence, never a gate.

### Mid-work session deaths (`session-died.json`) (RISE-0MXZYBWG00002MAO)

A session that died **after** producing its own uncommitted WIP — a model
output-token truncation mid-slice — must never earn the no-work exemption
above, because it did write. Instead the drive's spawn-time infrastructure
retry records the mid-work death in the child's worktree as
`<worktree>/.worklog/session-died.json` (`record_session_died`, written
instead of the no-work record, never for a `CHILD_CLEAN`/`CHILD_NO_WORK`
child) and the next `phase_start` clears it
(`clear_session_died`). `phase_parent` reads that record
(`read_session_died`) in both the `skip-in-progress` and `implement` branches
and reports the child on the **implement-next** path instead of routing its
partial WIP to `finish` — whose red gate would reach `reset-for-retry` and
discard exactly the work the retry exists to preserve. The record also
keeps a budget-exhausted child resumable on the next `drive` (its release to
`open` leaves the WIP in the worktree). Like `spawn-failure.json` it lives
under `.worklog/`, so it never counts as work, and it is fail-open: a
missing/unreadable record simply leaves the normal routing unchanged.

### How the guard reads it

`_child_main_checkout_violation` returns **no violation** for a child carrying
recorded spawn-failure evidence (matched by child id): a session that died
before writing cannot have produced the foreign dirt, so those surfaces are
pre-existing and unrelated. `phase_parent` then reports the child for
implementation in both branches — the `skip-in-progress` path and the
`implement` path — with `report["spawn_failure"]` carrying the evidence and a
message saying it is **startable again**, so the next `drive` re-spawns it
without manual intervention.

Evidence-free children keep the full guard: a child that genuinely wrote into
a sibling worktree still fails closed (SA-0MW5FIJNQ002Z24I), and an unreadable
or foreign-child record is ignored so the guard applies unchanged. Residual
limit: a session that wrote into a foreign surface *and* died before doing the
work it owns is indistinguishable from a spawn failure once the driver has
recorded the failure — the record is only written when the child's own
worktree is genuinely empty.

Regression coverage:
`skill/implement/tests/test_drive_sibling_worktree_stray.py`
(`TestSpawnFailureEvidence`, `TestSpawnFailedChildIsStartableAgain`,
`TestDriveRecordsSpawnFailureEvidence`) — real git fixture repositories, both
`phase_parent` call sites, and the end-to-end drive→parent handoff.

### Two release semantics: killed session vs never-started session (SA-0MWLDZFL4006I9YY)

A failed child session leaves a claim behind (the assignee is a scheduling
hold, see the [assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)),
so the **surviving** driver releases it. *How* it is released depends on
whether the session ever ran, because that decides which recovery still
applies:

| Spawn outcome | Classification | Durable write | Why |
|---|---|---|---|
| Session ran and was **killed/timed out** (or failed for any other unclassified reason — a traceback, a red gate) | `unknown` | status stays `in-progress`, assignee cleared (`_release_orphaned_child_claim`) | The session may have produced work in its worktree. Keeping `in-progress` is what makes `implement.py finish` and `drive --finalise-stranded` still apply; clearing the assignee is what lets the finaliser claim the item at all. |
| Session **never started** — an `infrastructure`-classified provider/model failure (unservable `enabledModels` pattern, missing API key, transient `Provider finish_reason: error`) whose infra-retry budget is also spent | `infrastructure` | status `open` with an empty assignee (`_release_provider_failed_child`) | Nothing exists to finish or finalise: no session ever ran, so there is no worktree content of the child's own and no work in flight. `open` is the state `wl next` / the next `drive` reclaims without manual cleanup, whereas a lingering `in-progress` would need an `implement.py abort`. |

The two helpers are both idempotent and both leave a durable comment on the
child naming the provider/model and the remedy; the drive report carries
them apart, under `child_release` (provider failure, released to `open`) and
`claim_release` (killed session, claim cleared in place), so an operator can
tell which recovery path the child is on. Neither helper sets
`needsProducerReview` — that flag remains the only persistent hold. The
release never masks the failure: the chain still stops with `failed_child`.

Cross-reference: the classification vocabulary is
`classify_spawn_failure` / `SPAWN_INFRA_REASONS` (`infrastructure` vs the
fail-safe `unknown`); the killed-session release semantics are documented in
[Assignee release when a kill cannot run an exit hook](#assignee-release-when-a-kill-cannot-run-an-exit-hook-sa-0mvvf75za007xnkb).

### Ambient-dirt baselines (SA-0MWL0XX88000E38K)

The spawn-failure exemption above covers a child whose **session died**. It
does not cover the *other* false positive: a **never-spawned** child whose
worktree is simply empty while the repository already holds unrelated
in-flight work (a dirty main checkout and/or dirty sibling worktrees). The
guard has no notion of time on its own, so it attributed that ambient dirt to
the child and `parent`/`drive` refused the common case at the start of a
child.

The placement guard is therefore **baseline-aware**. `_snapshot_foreign_surfaces`
captures, for every foreign surface (the main checkout plus each registered
sibling worktree), the dirty paths, their porcelain status and the surface
HEAD. `_foreign_surface_offenders_since` compares a fresh snapshot against
the baseline and reports only paths/commits that are **new or changed since**
the baseline. `_child_main_checkout_violation` takes an optional `baseline`:
with one it reports only those post-baseline offenders, and with none it runs
the legacy full scan unchanged (no existing caller regresses).

- **`phase_start`** records the baseline (`record_session_baseline`) in
  `<worktree>/.worklog/session-baseline.json` once the worktree exists and
  before any session runs. Under `.worklog/`, it is never work
  (`_classify_child_worktree` stays `CHILD_CLEAN`; `_has_worktree_changes`
  stays false) and disappears with the worktree.
- **`phase_drive`** refreshes the baseline immediately **before** each
  spawned session, so everything that session writes is attributable on the
  next `phase_parent` pass.
- **`phase_parent`** supplies the persisted baseline to both
  `_child_main_checkout_violation` call sites (the `skip-in-progress` path and
  the `implement` path) via `_resolve_child_baseline`. When no record exists
  yet (a never-spawned child) it records an **ambient** baseline first, so
  pre-existing dirt is never attributed to that child.
- **`finish` seals the baseline on a passing placement gate
  (SA-0MXK98N5J0078DQ1).** Step 0.5's placement gate is a session's
  authoritative post-session verdict: when it passes, `finish` re-records the
  baseline with a `sealed_at` marker (`seal_session_baseline`, best-effort — a
  missing/unwritable worktree is a warning, never a hard error). Only an
  existing record owned by the child is sealed: a hand-driven finish with no
  record writes nothing, and a corrupt or foreign-child record is never
  replaced. A gate failure never seals, so a violating session's baseline
  stays frozen.
- **A sealed baseline is re-captured once the session is over.**
  `_resolve_child_baseline` refreshes a sealed record when
  `_probe_child_lock(child_id)` reports **no live holder**: dirt that appeared
  after a clean verdict cannot be the child's write, and refusing it for ever
  is the livelock this item fixes. A **live** holder keeps the baseline its
  session started from, and an **unsealed** record (crash/timeout, or a gate
  that refused) is never re-captured — fail closed by design. Full lifecycle:
  [ambient-dirt baselines](worktree-isolation.md#ambient-dirt-baselines-pre-existing-dirt-is-never-a-placement-violation).
- **Fail-safe fallback.** A record that exists but is corrupt, unreadable or
  names another child is never trusted: `_resolve_child_baseline` returns
  `None` and the legacy full scan applies. The genuine post-baseline write
  still fails closed, naming the offending paths, the offending sibling
  root(s) and the child's own worktree.
- **Pre-existing dirt is labelled, not hidden (RISE-0MWOIAXAG008HMK3 AC3).**
  When an offending surface was already dirty at the baseline, both violation
  builders — `_format_baseline_violation` (used by
  `_child_main_checkout_violation`) and the sibling branch of
  `_worktree_placement_violation` — add a labelled pre-dates clause
  (`PRE_EXISTING_DIRT_CLAUSE`) naming those paths and stating that they
  pre-date the session and are not attributable to the child. The finish-time
  guard gains the same clause by receiving the worktree's persisted session
  baseline (`read_session_baseline(worktree_path, work_item_id)`) from
  `phase_finish`; its detection is unchanged, so a dirty live sibling holding
  cwd still fails closed. Pre-existing paths are excluded from the offender
  listing, so no path is named twice, and a violation with no pre-existing
  dirt carries no pre-dates clause.

Regression coverage:
`skill/implement/tests/test_drive_sibling_worktree_stray.py`
(`TestForeignSurfaceSnapshotPrimitive`, `TestSessionBaselineRecord`,
`TestNeverSpawnedChildIgnoresAmbientDirt`, `TestDriveSpawnsDespiteAmbientDirt`,
`TestBaselineAwareGenuineStray`, `TestViolationMessageNamesPreExistingDirt`,
`TestWorktreePlacementViolationPreDates`).

### The test suite is driven-session independent (SA-0MWJHN2I8005E7BK)

The regression tests above call `phase_drive` directly: they play the parent
driver, not a driven child. But `implement.py finish`'s full-suite gate runs
*inside* whatever session invoked it, and a driven child session exports
`IMPLEMENT_DRIVE_ACTIVE=1`. `run_tests.py` preserves the inherited environment
(only git-repository overrides are stripped), so without isolation that marker
reaches the suite and `phase_drive`'s recursion guard refuses every direct
drive test — the tests are red purely because of *who ran the suite*, not
because of any code change.

`skill/implement/tests/conftest.py` therefore neutralises the ambient markers
with an autouse fixture (`_no_ambient_drive_marker`): it removes
`IMPLEMENT_DRIVE_ACTIVE` and its sibling `IMPLEMENT_KEEP_WORKTREE` for every
test in the package. The convention mirrors the existing ambient-env
neutralisation for `GIT_INDEX_FILE` and the lock-wait timeouts. A test that
wants to simulate a driven context re-sets the marker inside its own body
(`monkeypatch.setenv(implement.DRIVE_RECURSION_ENV, "1")`); monkeypatch
unwinds LIFO, so the in-test value wins over the fixture and is restored at
teardown. The mechanism is documented in the conftest docstring; this note
records *why* the suite must be deterministic under either ambient state — the
parent-driven full-suite gate is exactly where a real driven chain's audit
verdict is computed.

## Stale worktree debris is never evidence (WL-0MWQLHDOS006CAIH)

The placement guards above scan **every** registered sibling worktree, which
is what caught the stray child of SA-0MW5FIJNQ002Z24I — but a checkout also
accumulates debris that never changes: `/tmp/wl-*` scratch trees from old
manual checks, and the leftover trees of work items that are already
`completed`/`deleted`. Because that debris is dirty forever, **every**
subsequent clean child in that checkout was refused until an operator pruned
the trees by hand (observed on the epic drive `WL-0MW50EHZ6007QBPB`: four
unrelated surfaces named for a clean child).

### What counts as a live foreign surface

`_is_live_foreign_surface(sibling, worktree_path, repo_root)` decides, in this
order, and is applied at both `_child_main_checkout_violation` and
`_worktree_placement_violation` (via `_sibling_worktree_containing`'s caller):

1. **Out of scope ⇒ never evidence.** A sibling outside the repository's
   worktree root (`.worklog/worktrees/`, `DEFAULT_WORKTREE_DIR`) is scratch
   debris. The comparison is only meaningful when the child's own worktree
   lives inside that root; a child working elsewhere (a custom
   `--worktree-path`, an ad-hoc tree — as in the regression fixtures) leaves
   the scope unknown, so nothing is filtered and the pre-fix fail-closed
   behaviour is kept.
2. **Terminal owner ⇒ never evidence.** The owning work item is read from the
   directory name (`_worktree_path_to_item_id`: `wl-<ID>-<slug>`,
   `audit-exec-<ID>`) and resolved with `wl_show` in
   `_worktree_owner_is_terminal`, which answers live / terminal / unresolved. A
   `completed`/`in_review`/`done`/`deleted` owner has no live session to race,
   so its dirt predates the run — wherever the tree lives.
3. **Concurrently held ⇒ never evidence.** A sibling whose owning item holds
   a **live `child-<id>.lock` from a different session** is being written by
   that concurrent session, not by the child under check
   (`_sibling_lock_is_different_live_session`, MS-0MX65PZJN008S1BM). This is
   the lock-based exemption that lets two `implement.py drive` runs share one
   checkout — see [Concurrent drives in one
   checkout](#concurrent-drives-in-one-checkout-ms-0mx65pzjn008s1bm).
4. **Everything else is evidence.** A dirty, in-scope sibling of a
   **non-terminal** item with no such lock still fails the run closed with the
   unchanged message naming the sibling and its paths.

Unresolved ownership is **fail-closed**: an untagged directory name
(`wl-test-ff`), an unavailable `wl`, or a lookup that returns another item
keeps the surface as evidence and logs a warning. Each skipped surface emits
one `LOG.info` line naming the tree and the reason, so an operator can see why
a previously-blocking tree no longer blocks. Nothing is ever removed
programmatically — the tree stays the operator's decision.

**Bounded cost.** The filter runs only for a sibling that is already known to
be dirty, and the worklog lookup only for an in-scope dirty sibling: the
child's own worktree carrying work, or a registry with no dirty trees, still
costs no `wl` subprocess. The child-lock probe (a `stat`, an `open` and a
non-blocking `flock`) likewise runs only for a dirty, in-scope, non-terminal
sibling.

### The prune remedy (`scripts/hygiene_check.sh`)

The hygiene script reports both debris classes — in text and in `--json`
(`{"check":"debris_worktrees","status":"notice","outside_root":[…],
"terminal_owner":[…],"remedy":…}`) — and prints the remedy, which only an
operator may run:

```bash
git worktree remove <path> && git worktree prune
```

The finding is a **notice**: it never raises the script's exit code, so every
pre-existing check keeps its exit-code and warning semantics. Owner lookups
run on a bounded thread pool (a few dozen leftover trees resolve in about a
second), and an unresolvable owner is never guessed — unreported here
(fail-open), still fail-closed in the guard.

Regression coverage:
`skill/implement/tests/test_drive_sibling_worktree_stray.py`
(`TestWorktreeItemOwnership`, `TestChildMainCheckoutViolationDebrisFilter`,
`TestPlacementViolationDebrisFilter`, `TestPhaseParentIgnoresStaleDebris`,
`TestDebrisSkipIsReported`) and `tests/test_implement_stash_hygiene.py`
(`TestDebrisWorktreeReports`). Documentation of record:
[worktree isolation](worktree-isolation.md#the-placement-guard).

### Orphaned audit execution worktrees (`audit-exec-*`)

A separate debris class is owned by the **audit** skill, not the implement
workflow: every audit runs its F3 suite in a throwaway `audit-exec-<id>`
worktree under the host root's `.worklog/worktrees/`, removed by
`_remove_execution_worktree` on every normal exit path. A SIGKILL or an
external rc=124 per-audit timeout reaches no teardown, so the directory and
its registration persist (and `git worktree prune` cannot clear them — the
directory still exists). Measured 2026-12-12: 18 orphans, 391 MB.

`audit_runner._reap_orphaned_execution_worktrees` is the bounded backstop,
called from `_phase_gate` at **audit start** (reaping stale entries for the
same host and recording what it removed in the merge-gate evidence). The
liveness rule is marker-based, never a guess:

- creation writes `audit-exec-<id>.owner.json` with the owning `pid` and
  `created_at`;
- **provably dead** pid (gone, or a zombie) → reaped (`owner_dead`);
- a pid that **answers** `os.kill(pid, 0)` → kept (`owner_alive`), however
  old — a live owner *is* a live audit;
- no usable pid and older than `EXECUTION_WORKTREE_MAX_AGE_DEFAULT` (24 h)
  → reaped (`stale_older_than_max_age`); younger → kept.

The current run's own issue id is always excluded, each decision is logged
on stderr naming the target and its reason, and the reaper is idempotent and
fail-soft: no candidates means no git calls and no output, a per-target
failure is logged and recorded but never raised, and an unclassifiable
registration probe keeps the target. It is a **backstop, never the only
cleanup** — `cmd_issue`'s `finally` still removes the worktree itself on every
normal exit.

**Reporting path.** `scripts/hygiene_check.sh` runs
`check_audit_exec_worktrees`, which reports the count, total size and each
path in text and `--json`
(`{"check":"audit_exec_worktrees","status":"notice","count":N,
"total_bytes":B,"entries":[…],"remedy":…}`). Like the debris classes above
it is a **notice** that never changes the script's exit code; a leftover whose
owner is long gone is removed only by an explicit operator decision
(`git worktree remove <path> && git worktree prune`).

Regression coverage:
`skill/audit/tests/test_audit_runner_exec_worktree_reaper.py` and
`tests/test_implement_stash_hygiene.py` (`TestAuditExecWorktreeReports`).
Documentation of record:
[worktree isolation](worktree-isolation.md#audit-execution-worktrees-audit-exec--and-their-reaper-sa-0mxl2du2x0076mvo).

## Concurrent drives in one checkout (MS-0MX65PZJN008S1BM)

Two `implement.py drive` runs may legitimately share one checkout. Each drive
spawns a child session that writes in **its own** worktree, so while drive B's
child is mid-write in `wl-B2-…`, drive A's guard sees that sibling's dirty set
*genuinely grow* since A's child's baseline. The terminal-owner filter above
does not help — B2's item is `in-progress` and its session is very much alive
— so before this change drive A aborted its own child with a false-positive
placement violation naming B2's paths (observed 2026-12-02 between
`MS-0MX5VC4C10071IW9` and `MS-0MX54S4JV005J92H`; the only workaround was
per-child `start`/`finish` by hand).

### The lock-based exemption

A sibling whose owning item already holds a **live child lock** is, by the
same evidence the child lock relies on, being worked by a session. When that
holder's `session_id` (`_probe_child_lock` returns the live holder metadata)
differs from the current session (`_current_session_id`, the same value
`_new_child_lock` records), the sibling's dirt is that concurrent session's
work and `_is_live_foreign_surface` returns `False`. One exemption covers both
placement guards because `_child_main_checkout_violation` and
`_worktree_placement_violation` both route through `_is_live_foreign_surface`.

Attribution stays fail-closed everywhere else:

- **No lock** — nothing proves another session is writing, so the dirt is
  still attributable (the genuine stray write of SA-0MW5FIJNQ002Z24I).
- **Stale lock** — `_probe_child_lock` reclaims a dead holder as `None`, so a
  leftover lock file never exempts a surface.
- **Unreadable/unknown metadata** — reported as an `unknown` holder, so it is
  not treated as a different live session.
- **Same session** — a lock held by *this very* session is this session's own
  re-entrant holder chain, not a concurrent race, so it stays reportable.

**Accepted risk.** While the sibling's owner holds a live lock, a genuine
stray write by our child *into that live sibling* is no longer attributed.
This is accepted: the concurrent-write race is far more common than a child
deliberately writing into a sibling another session is actively editing, and a
write into a sibling with no live lock still fails closed.

**Bounded cost.** The probe runs only for a dirty, in-scope, non-terminal
sibling, after the worklog lookup, and costs a `stat`, an `open` and a
non-blocking `flock` — never a `wl` subprocess.

Regression coverage:
`skill/implement/tests/test_drive_sibling_worktree_stray.py`
(`TestConcurrentSessionLockExemption`): different-session live lock ⇒ not
attributable at both guards; no lock / stale lock / same-session lock ⇒ still
attributable; the exemption is logged. Cross-reference:
[worktree isolation — concurrent drives](worktree-isolation.md#concurrent-drives-in-one-checkout).

## Concurrent foreign-worktree churn is never evidence (AH-0MXSU0QKW0040NWP)

A driven child can finish while **another** session working another item in
its own tagged worktree commits and starts a rebase there. The baseline
comparison alone cannot tell that churn from a stray write: every path that
appeared on the sibling since the child's baseline was attributed to the
child, and the drive reset the child's worktree — discarding real work
(incident 2026-12-18, child `AH-0MXF0K6AM006CZ2D` while
`AH-0MXCE2HH9004ZEHJ`'s session committed and rebased).

Attribution is therefore **evidence-based**: `_sibling_attribution_evidence`
exempts a sibling surface whose post-baseline churn proves another git session
produced it, and `_attributable_foreign_paths` (the single attribution seam)
applies that evidence for both placement guards.

| Evidence | Effect |
|---|---|
| Every commit the sibling gained since the baseline `HEAD` is subject-tagged with the sibling's **own** work-item id (`<SIBLING-ID>: …`, resolved from the worktree directory name via `_worktree_path_to_item_id`) | the paths those commits touch are exempt, and a commit gain that is entirely the sibling's own is not reported as this child's (`ahead_added` cleared) — no live child lock is required (SA-0MXNMJ8HI003QFE9) |
| An in-progress `rebase` / `merge` / `cherry-pick` / `revert` marker in the sibling's git dir | the whole sibling surface is exempt, and its post-baseline commit gain is not reported — a file-write stray can never create such a marker |

The **own-item** requirement is the fail-closed core of the rule: a commit
tagged with a *third* item's id proves nothing about who wrote into *this*
surface, so only the id the sibling worktree directory names discounts it.

Fail-closed everywhere else:

- **No baseline** — the evidence filter does not apply at all; the legacy
guard reports every non-excluded path.
- **Untagged or ambiguous commit subjects**, commits tagged for *this* child,
and commits tagged for a **third** work item stay attributable; the violation
names each such gained commit (sha and subject) so the operator sees why the
surface was not discounted.
- **Untagged worktree directories / unreadable commit ranges / git failures**
stay attributable (no evidence ⇒ no exemption).
- **Path-scoped** — an unrelated plain dirty path that coexists with a
sibling-owned commit is still refused; the exemption never becomes a blanket
surface amnesty.
- **Logged** — every exemption is reported by one informational log line naming
the surface, the paths and the evidence.

**Fresh baseline after a reset.** The reset-to-dev recovery discards the
child's WIP, so its `<worktree>/.worklog/session-baseline.json` (describing the
pre-reset ambient state) is stale: the very next parent-phase scan would
re-attribute the foreign churn against it and abort the drive with
`sessions_spawned=0`. `_reset_child_worktree` clears the record
(`baseline_cleared`; `git clean -fd` never removes it — `.worklog/` is
gitignored) and the drive records a fresh ambient one via
`_refresh_session_baseline_after_reset` (`baseline_refreshed`), both reported
on the `reset-for-retry` entry.

Regression coverage:
`skill/implement/tests/test_drive_sibling_worktree_stray.py`
(`TestConcurrentForeignWorktreeChurn`, `TestSiblingCommitAttributionEvidence`)
and `tests/test_implement_drive_recovery.py`
(`TestNonTerminalResetForRetry`).
Cross-reference:
[worktree isolation — the placement guard](worktree-isolation.md#the-placement-guard).

## Assignee release when a kill cannot run an exit hook (SA-0MVVF75ZA007XNKB)

A non-empty `assignee` is a **scheduling hold** (see the
[assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)
— canonical wording, cross-referenced rather than restated): `wl next` skips
a held item, so an item left on a lingering agent claim is invisible to
dispatch. The shared `StatusLifecycle` releases the assignee on every exit
path it controls, but three outcomes never reach a normal exit and need an
explicit durable write:

**Direct terminal writes release too.** `StatusLifecycle.update_status` — the
shared choke point every skill status write uses — releases any claim whenever
the transition leaves the active-work status (`in-progress`). A prose-only
skill (`plan`), the intake autoplan advance and a captured-status restore
(`effort-and-risk`) therefore cannot reintroduce the hold by omitting an
explicit `assignee=""`. Every non-empty assignee — including the producer
identity `Map` — is released; `needsProducerReview` is the sole persistent
hold and its flag is preserved. An explicit `assignee=` / `release_assignee=`
overrides the automatic decision. Full contract:
[assignee-release.md](assignee-release.md#direct-durable-writes-statuslifecycleupdate_status).

| Outcome | Who does not get to write | Who persists the release |
|---|---|---|
| SIGTERM / SIGINT | the interrupted phase | `_signal_handler` → `_handle_signal_cleanup` → `_safety_reset_if_in_progress` (status `open` **and** `assignee=""`) |
| Per-child session timeout (`drive --child-timeout`) | the killed child session — `subprocess.run(timeout=…)` is a `SIGKILL`, so no Python exit hook runs | the **surviving** driver: `_release_orphaned_child_claim` in `phase_drive`'s spawn-failure path |
| `finish` subprocess overruns its bound inside `phase_parent` | the killed `finish` — `_invoke_implement` now maps `subprocess.TimeoutExpired` to `None` instead of propagating | `phase_parent::_run_finish` failure path → `_release_orphaned_child_claim` |
| Unclassified exception in `phase_start` / `phase_finish` | the crashing phase (Python exits without a classified branch) | the new `except Exception` guard in each phase → `_safety_reset_if_in_progress` |

The safety reset is **lock-aware** (SA-0MX9FP1FE001RFX0): the release is
retried up to three times with a short bounded delay after reaping the
worktree's process tree (`cleanup_worktree_processes`) — the stale store lock
is typically held by an orphaned hook process from the failed git step, so the
reap is what frees it and yields the normal `open`/`assignee=""` transition.
When every attempt fails, `_safety_reset_if_in_progress` returns
`{"released": False, "remedy": str}` and `phase_finish`'s unexpected-error path
appends the remedy to `report["message"]`, logs it and posts a best-effort
work-item comment: the message names the stale lock
(`.worklog/worklog-data.jsonl.lock`) and the operator-run `wl unlock` remedy.
Clearing a foreign process's lock is never attempted — only the remedy is
recorded.

### `_release_orphaned_child_claim` semantics

The timeout counterpart of the signal-path safety reset. It releases **only an
`in-progress` child**, and it **keeps the status**: the existing recovery paths
depend on it — `phase_parent` re-finishes a child whose worktree still holds
the work, and `drive --finalise-stranded` requires `in-progress` plus an
assignee that is either empty or the driver's own. Clearing the assignee first
is what lets that finaliser run at all (it refuses a child "claimed by"
someone else).

Every other state is untouched, so a terminal item is never disturbed. The
helper is idempotent: a child whose own failure path already reset it holds no
assignee and produces no write. The release never
masks the original failure — the chain still stops with `failed_child` and the
report carries the release under `claim_release` / `orphaned_claim_release`.

### Residual window

A process killed by `SIGKILL` with **no surviving supervisor** cannot write
anything, so its claim survives until the reaper clears it. The
TTL-bounded stale-claim reaper (`skill/shared/claim_release.py::reap_stale_claims`,
default 24 h) now closes that window: it runs after a successful `wl sync`
through `skill/shared/worklog_sync.py`, releases claims on non-terminal items
older than the TTL, never clears the `needsProducerReview` flag and never
touches a `completed`/`deleted` item, and records every release as a comment
naming the previous assignee
(SA-0MW0F91KN004J06U; reference:
[assignee-release.md](assignee-release.md#3-stale-claim-reaper-reap_stale_claims)).

Every in-tree kill path also has a surviving writer — the signal handler, or
`drive` / `phase_parent` — and the session-end backstop
(`release_session_claim`, invoked by the end-of-session report, plus the
`signal_release` guard used by the read-only `refactor` / `find-related`
lifecycles) releases a session's own claim when it ends without reaching a
lifecycle exit. A `SIGKILL` with no supervisor is therefore bounded by the
reaper TTL rather than unbounded.

### Tests

The release is proved **across a real process boundary**, not by inspection:

```bash
pytest -q tests/test_implement_signal_safety.py
```

- `test_signal_kill_releases_the_assignee[SIGTERM|SIGINT]` — a real
  `implement.py start` subprocess is held open by a `git` shim on
  `git worktree add` (after the claim, before the worktree), sent a real
  signal, and the persisted `status`/`assignee` are read back from a real `wl`
  store: `open` / `""`, exit code 2.
- `test_timeout_killed_child_releases_the_assignee` — `phase_drive` with a
  fake `pi` that never exits and `child_timeout=1`: the real timeout kill
  happens, the child stays `in-progress`, and the persisted assignee is `""`.
- `test_phase_start_unexpected_exception_releases_the_claim` and
  `test_phase_finish_unexpected_exception_releases_the_assignee` — the
  unclassified-crash guards.
- `test_phase_parent_releases_a_child_claim_after_a_finish_timeout` and
  `test_invoke_implement_timeout_returns_none` — the `phase_parent` timeout
  path.

The matrix in `tests/test_assignee_release_all_skills.py` additionally
exercises `_release_orphaned_child_claim` as a release-only entry point, and
the discovery guard keeps any future assignee-mutating entry point classified.

## Finalisation ordering and the audit-dispatch hold (SA-0MVXUSK02003ZMDN)

Parent **SA-0MVWFPI31000HP3H** (Only mark as complete when fully complete).

### The race this ordering closes

The herdr downtime dispatcher selects an audit candidate from items that are
terminal (`completed` / `in_review`) and not on an assignee hold
(`selectAuditCandidate` → `isAssigneeHeld`, ContextHub
`packages/herdr/src/downtime-worker.selection.ts`). The implement skill's only
hold mechanism is that non-empty `assignee`; a terminal item with an empty
assignee is dispatchable.

`phase_finish` used to write the terminal `completed`/`in_review` transition
and release the assignee inside its `StatusLifecycle` block and then return,
while the completion comment, the worktree cleanup and the belt-and-suspenders
post-push full-suite verification still ran **after** the transition. In that
window the item was a valid audit candidate, so the dispatcher could dispatch
an audit that raced a still-running implement session, producing duplicate or
conflicting work and audit records.

### The contract

Design A (verify-then-transition, decided in SA-0MVXUSED6008J04R) makes the
terminal write **and** the assignee release the implement run's **last
lifecycle action**:

- Every step that can still change the work item — the read-only post-push
  verification, the completion comment and the (non-deferred) worktree
  removal — runs **inside** the held, non-terminal `StatusLifecycle` window.
  The item is `in_progress` with the assignee held throughout, so it is never
  an audit-dispatch candidate while the run is unfinished.
- `finish` therefore returns only when the run is **fully complete**: a
  returned `finish` means the store already holds `completed` / `in_review`
  with an empty assignee.
- The read-only terminal-status read-back (`_assert_terminal_status`,
  OSL-0MVME1PI5005WU58) runs after the write and before `finish` returns; a
  lost write still fails loudly.

The hold is the ordinary assignee claim — no new hold type and no dispatcher
change. It is released exactly once, by the `StatusLifecycle` exit that writes
the terminal status, so the
[assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)
is preserved: a finished item is never left on a hold.

### Ordered finalisation steps

`phase_finish` performs, in order (all inside the `StatusLifecycle` window
until the terminal write):

1. build → test gate (full scope on a gated dev/main push, changed scope
   otherwise) → commit → dev push (pre-existing)

   The changed-scope gate's node/vitest selection order (group → convention
   mapping → full fallback) and its real-gate proof are documented in
   [node-vitest-selection-order.md](node-vitest-selection-order.md)
   (SA-0MW0LNT970057DM9); the union of every matched group that the gate runs
   is documented in
   [Changed-scope group union in the finish gate](#changed-scope-group-union-in-the-finish-gate-sa-0mvejihig003wth9).
   A gated push runs the full suite at the gate itself and Step 3b reuses
   that tree-bound verdict — one suite execution per finish
   (SA-0MXP8JKL6006U6W8).
2. local `dev` fast-forward and post-push ancestry assertion (pre-existing)
3. **read-only post-push verification** — resolve the full-suite verdict for
   the pushed tree from the test cache; never executes a suite. `green` /
   `not_applicable` permit the transition; `red` / `missing` **refuse** it —
   the item is released to `open`, the failure is routed, and the
   pushed commit is retained, never reverted (SA-0MVXUSJ2P009T97H AC4).
   Routing is decided on the verification **entries** (a `red` entry ⇒ critical
   blocking `test-failure` item; no `red` entry ⇒ no worklog item — a ledger
   line in `.worklog/logs/gate-artefacts.jsonl` plus a comment on the reporting
   item, SA-0MY9C05O1005X92B), see [triage-routing.md](triage-routing.md)
4. worktree removal (deferred when the tree is a driven child's cwd or
   `--keep-worktree` was passed — ownership passes to the driver/caller, so
   the deferred cleanup is **not** a remaining lifecycle step)
5. post-push parent-branch sync (pre-existing)
6. **completion comment** (commit hash, branch, verdict provenance, retained
   tree) — before the terminal write, so no comment follows it and the
   audit-freshness ordering rule holds (SA-0MTHC710X003ORZM)
7. **terminal write** — `completed` / `in_review` + assignee release, issued
   by `StatusLifecycle.__exit__`: the run's last lifecycle action
8. terminal-status read-back (`_assert_terminal_status`)

The same ordering applies to the two other implement paths that advance an
item: `phase_parent` posts its per-child summary **before** the parent's
terminal write, and `_finalise_stranded_child` posts its finalisation comment
before the stranded child's write (design A §3).

### Interruption semantics

An interruption before step 7 leaves the item non-terminal — see
[Recoverable interruption and idempotent re-run](#recoverable-interruption-and-idempotent-re-run-sa-0mvxusjjy009hmq0).
An interruption **after** the terminal write cannot regress the item: no
lifecycle-relevant work remains, and the read-only read-back plus the
stale-claim reaper bound the residual window.

### The regression test that pins the invariant

`skill/implement/tests/test_finish_finalisation_ordering.py` drives the real
`phase_finish` state machine (only its external boundaries patched) and
asserts:

- the ordered timeline: the post-push verification, the completion comment
  and the cleanup all precede the terminal write; the read-back is the
  phase's last action;
- audit candidacy at each post-push checkpoint (the item is never a valid
  candidate there) and the single post-terminal candidate transition;
- the final store state — `completed` / `in_review` with an empty assignee;
- the post-push verification's cache-only semantics and its `red` / `missing`
  refusal (SA-0MVXUSJ2P009T97H AC4);
- the comment-before-write ordering for `phase_parent` and
  `_finalise_stranded_child`.

## Recoverable interruption and idempotent re-run (SA-0MVXUSJJY009HMQ0)

An implement run interrupted **after** a commit/push but **before** its final
lifecycle action (the terminal `completed`/`in_review` write, design A —
SA-0MVXUSED6008J04R) must never leave the item stuck in a terminal state for
work that did not finish. Every such exit releases the item and records what
survived, once:

| Interruption | Status after | Assignee | Record |
|---|---|---|---|
| `SIGTERM` / `SIGINT` during `finish` (after the commit) | `open` | cleared | `Run interrupted: SIGTERM during the finish phase.` comment naming the commit, branch, worktree fate and resume command |
| classified `RuntimeError` exit after the commit (push, ancestry, guard, verification refusal, sync, failed read-back) | `open` | cleared | one `Run interrupted: finish failed (…)` comment |
| unexpected exception after the commit | `open` | cleared | one `Run interrupted: unexpected error (…)` comment |
| `phase_abort` | `open` | cleared | `Implementation aborted.` (worktree removed, unchanged) |

Two stable markers make the records idempotent:
`COMPLETION_COMMENT_MARKER` (`Implementation complete.`) and
`INTERRUPTION_COMMENT_MARKER` (`Run interrupted`). Each is deduplicated on the
marker **plus the commit hash**, read from the item's comments via
`StatusLifecycle.show` (fail-open: an unreadable store posts the record rather
than dropping it), so retrying an interrupted `finish` never stacks a second
completion comment and a repeated signal never stacks a second interruption
record.

The retained-state record answers the three questions a recovery needs —
what state was retained (`open`, empty assignee, stage unchanged, hence not
an audit-dispatch candidate), whether work was published (the commit, marked
`pushed to dev` or `committed locally, not pushed`), and how to resume:

```bash
python3 skill/implement/scripts/implement.py finish <id>
# tree already removed (the plain signal path): recreate it first
python3 skill/implement/scripts/implement.py start <id>
```

Re-running `finish` converges through the **existing** paths rather than a new
state machine: a commit that already reached `dev` makes the branch diff-free,
so the run takes the ordinary no-op-push path (commit → push no-op → ancestry
→ read-only post-push verification → completion comment → terminal write).
Recreating the tree with `start` forks from `dev`, which now contains the
pushed commit, so the same no-diff path applies. The report carries
`steps.completion_comment` (`posted` / `deduplicated` / `commit`) and
`steps.interruption_comment` (`recorded` / `deduplicated` / `commit`) as
structured evidence of both decisions.

Scope limit: the interruption context
(`_finish_progress_global` — work item, worktree, branch, commit, pushed) is
recorded from the commit step onwards and cleared when `phase_finish` leaves
its critical section, so an interruption **before** the commit records no
retained-state comment (nothing was published; the existing start-phase and
abort records cover it). A `SIGKILL` with no surviving supervisor still cannot
write: that window is bounded by the stale-claim reaper (above).

## Worktree discovery ownership (SA-0MX3DNVAQ0094JCB)

`_discover_worktree(work_item_id)` returns the requested item's own linked
worktree or `None` — never another item's tree. `.implement_state.json`'s
`work_item_id` is the single authoritative ownership record: the directory
name is not authoritative, the state file is.

- **Owner-checked candidate.** A `cwd` candidate — in either the
  `cwd/.implement_state.json` branch or the `.worklog/worktrees` cwd branch —
  is accepted only when it is a registered linked worktree (`.git` is a file)
  **and** its state file records `work_item_id == <id>`. A mismatched or
  unreadable state file, or a missing one in the `.worklog/worktrees` branch,
  is skipped, never returned.
- **Main-root scan.** After rejecting the `cwd` candidate, discovery scans
  `.worklog/worktrees/wl-<id>-*` anchored at the **main checkout**
  (`_get_repo_root()`, falling back to `cwd` for non-git/legacy callers), so a
  command run from inside a foreign worktree still finds the requested item's
  own tree in the main checkout.
- **Deterministic multi-match.** Among several `wl-<id>-*` matches the tree
  whose state file records `<id>` wins; with no state-file holder the
  lexicographically first path is returned, deterministically across runs.

The same ownership rule is the single predicate behind cleanup resolution and
removal: `_resolve_cleanup_worktree` disqualifies a candidate whose state file
records a different item, and `_remove_finished_worktree` refuses such a tree
(`retained_other_item: true`, reason naming the actual owner and the
copy-pasteable `implement.py cleanup <owner-id> --worktree-path <path>` remedy —
the token and semantics `phase_cleanup` already uses). When ownership cannot be established
discovery returns `None` so the caller starts a fresh tree; forward progress
is never bought at the cost of touching a foreign tree.

Regression coverage (real temporary git repositories and linked worktrees, no
mocking of `_discover_worktree`, `_get_repo_root`, `read_state` or
`_is_worktree`):
`skill/implement/tests/test_implement_worktree_discovery_ownership.py`.

## Worktree removal ownership (SA-0MVTE8XAJ002IUDR)

Exactly one owner removes a worktree, decided by context. `finish` used to
remove it unconditionally right after the dev push, which deleted the
**finishing session's own cwd** whenever that session was standing in the
tree: Pi's bash tool then refuses every command with `Working directory does
not exist`, while absolute-path `read`/`write` keep working. The session
degrades exactly when it must write its completion comment, render its report
and verify the pushed commit (evidence: driven child sessions
`RISE-0MVPZ31UJ000BC33` — 8 × `Working directory does not exist` — and
`RISE-0MVPZ32R1001LWWX`, which burned ~73 minutes that way).

| Flow | Who removes the worktree | When |
|---|---|---|
| Driven child session (`IMPLEMENT_DRIVE_ACTIVE=1`) | `implement.py drive` | After that child's session has exited, and only when the child is terminal and the tree is clean |
| Plain leaf session that opted in (`--keep-worktree` / `IMPLEMENT_KEEP_WORKTREE=1`) | The session (or an operator) | After the completion comment, the report and the post-push verification — as the session's **last** bash command. The comment and verification already ran inside `finish`, before the terminal write (SA-0MVXUSK02003ZMDN) |
| Plain leaf session (default) | `finish` | Immediately after a successful dev push (unchanged) |
| Parent/parent-phase flow | `phase_parent` (its own `finish` subprocess per child) | Each child is finished in its own subprocess and its worktree removed there — no session-level cleanup instruction applies |
| Aborted item | `abort` | Unconditionally — an aborted item is abandoned, not resumed |

### One predicate, two removal sites

`_should_defer_worktree_removal(keep_worktree)` is the single deferral
predicate. It reads only `IMPLEMENT_DRIVE_ACTIVE` (`"1"`), the explicit
`--keep-worktree` flag and `IMPLEMENT_KEEP_WORKTREE` (`"1"`) — the same `"1"`
convention as the drive recursion guard. It returns `(deferred, reason)` with
a **stable** reason token, in fixed precedence order:

| `reason` | Input |
|---|---|
| `driven-session` | `IMPLEMENT_DRIVE_ACTIVE=1` |
| `keep-worktree-env` | `IMPLEMENT_KEEP_WORKTREE=1` |
| `keep-worktree-flag` | `finish --keep-worktree` |

Combining them is idempotent (the tree is deferred once); `drive` refuses to
run inside a driven session, so the driver itself never inherits the
deferral.

Deferral is never silent — the `finish` report carries

```json
"steps": {
  "worktree_removal": {"deferred": true, "reason": "driven-session", "worktree_path": "…"},
  "worktree_cleanup": {"deferred": true, "path": "…", "reason": "driven-session", "command": "python3 skill/implement/scripts/implement.py cleanup <id>"},
  "worktree_removed": false
}
```

and the completion comment and the human (non-JSON) output name the retained
path with the exact remedy. `worktree_cleanup.command` is the reviewed
`cleanup` action (`_worktree_cleanup_command`) rather than a raw `git worktree
remove`, so the follow-up runs behind the same safety gates (terminal item,
clean tree, never the main checkout) and is an idempotent no-op when the tree
is already gone. When removal is **not** deferred the report carries
`deferred: false`, `command: ""` and `worktree_removed: true` on success
(`false` when the removal failed).

### What is skipped when removal is deferred

`finish` skips Step 6b (`cleanup_worktree_processes`) and Step 7
(`remove_state` + `_remove_worktree`) — the tree, its `wl-*` branch and
`.implement_state.json` all survive, so an interrupted run resumes onto the
same worktree instead of failing on `git worktree add`. Everything else is
unchanged: the main-checkout guard (Step 6c), the verified local-dev
fast-forward, the push, the ancestry assertion, the parent-branch sync, the
terminal-status write and its read-back all operate on the **main checkout**,
so deferring the removal cannot affect them.

The signal handler honours the same predicate: a `SIGTERM`/`SIGINT` during a
deferred finish still releases the item (`_safety_reset_if_in_progress`) but
leaves the tree in place. `phase_abort` is deliberately **not** deferral-aware
— abort removes the worktree unconditionally.

### Driver-side removal

`_remove_finished_worktree(work_item_id, worktree_path, repo_root)` is the one
removal path used by the driver and by the session-side `cleanup` action (see
below) — every deferred caller:

1. the path is known and exists — an absent tree is a reported no-op
   (`already_absent: true`, `removed: false`), so a repeat run is idempotent;
2. a readable `.implement_state.json` must not record a *different* work item
   — a foreign-owned tree belongs to that item's session, so it is retained
   (`retained_other_item: true`) with a reason naming the owner and the
   copy-pasteable remedy `implement.py cleanup <owner-id> --worktree-path
   <path>`; an absent or unreadable state file is not evidence of a foreign
   owner and keeps today's behaviour;
3. `_worktree_has_uncommitted_changes` must be false — uncommitted work is
   never discarded and the tree is retained (`retained_dirty: true`);
4. `cleanup_worktree_processes` runs first (self-exclusion contract
   SA-0MVJC5KNT0044L2B), then `_remove_worktree` with its own repo-root and
   `.git/`-directory safety gates; `remove_state` runs last.

`phase_drive` calls it **after** `spawner(...)` returns, on both terminal
paths: the spawn-success path and the `completed-late` branch (the exact path
the production incident took, where the session died after its push). The
child's `children_driven` entry records `worktree_removed` plus the
`worktree_cleanup` outcome, and every retained tree is named once in
`report["retained_worktrees"]` with a copy-pasteable remedy:

```bash
git worktree remove <path> && git worktree prune
```

A cleanup problem never fails the drive: a refused or failed removal is
recorded on the entry (and in `retained_worktrees`) and the chain continues.

### Start-of-run sweep

A drive interrupted between a session's exit and the driver-side removal
would strand that child's tree forever, so a drive sweeps leftover worktrees
of **terminal** children when it starts (`report["worktree_sweep"]`). The
sweep is bounded and best-effort — terminal children only, clean trees only,
never fatal. Note that `scripts/hygiene_check.sh` reports orphaned worktrees
only when their branch was deleted, so a deferred tree is otherwise invisible
to it.

### The session-side removal action: `implement.py cleanup <id>`

The opted-in plain leaf flow has no driver to remove its tree, and a raw
`git worktree remove` would bypass every gate above (dirty trees, process
cleanup, the repo-root refusal). `implement.py cleanup <work-item-id>
[--json] [--worktree-path <path>]` is the reviewed final step
(SA-0MVTHIZE0007EAKZ):

```bash
python3 skill/implement/scripts/implement.py cleanup <work-item-id> --json
```

**Ordering contract (stated in the function's docstring):** run it as the
session's **last** bash command. Removal deletes the tree the session stands
in, so nothing that needs the worktree cwd may follow — every later command
would fail with a deleted cwd. The comment, the report and any post-push
verification come first.

A session whose final `cleanup` reports `retained_dirty` or
`retained_non_terminal` records the retention in a work-item comment (with
the reported `reason`/`remedy`) and stops — it never forces the removal (the
action has no force switch). The retention is a reported outcome, and
re-running `cleanup` later is safe once the tree is clean and the item
terminal (`already_absent` is then a no-op success).

Gates, in order — a failure at any of them **retains** the tree and is
reported (never forced past, never silent), so a retained tree is a reported
outcome rather than a crash:

| Gate | Report field | Remedy printed |
|---|---|---|
| No worktree can be resolved | `retained_no_worktree` | Create/point at a tree (`--worktree-path`) |
| Status is not `completed`/`in_review` (`CLEANUP_REMOVABLE_STATUSES`) | `retained_non_terminal` | Re-run once the item is finished |
| Path resolves to the main checkout | `retained_main_checkout` | Inspect `.implement_state.json` (stale artifact) |
| Path exists but is not a linked worktree (`.git` is not a file) | `retained_no_worktree` | `ls -la <path>/.git` |
| State file belongs to a different item | `retained_other_item` | `implement.py cleanup <owner-id> --worktree-path <path>` |
| `_worktree_has_uncommitted_changes` is true | `retained_dirty` | `git -C <path> status`, then commit/discard |

Resolution order: a candidate (the `--worktree-path` override, then the
current directory) whose `.implement_state.json` records *this* item, then
the override as given, then `_discover_worktree(<id>)`. Removal itself is
`_remove_finished_worktree` — `cleanup_worktree_processes` →
`_remove_worktree(repo_root=…)` → `remove_state` — the same single path the
driver uses, so the action adds **no** deletion mechanism of its own.

**Idempotent.** An already-absent tree is a reported no-op success
(`already_absent: true`, `removed: false`, exit 0) that still calls
`remove_state`, so an interrupted workflow can simply be re-run and never
resumes a dead tree. The report carries `removed`, `path`, `already_absent`,
`retained_dirty`, `retained_non_terminal`, `retained_no_worktree`,
`retained_main_checkout`, `retained_other_item`, `removed_state` ("no state
file remains at the path"), `reason`, `remedy` and `message`.

### Tests

- `skill/implement/tests/test_finish_deferred_worktree_removal.py` — driven /
  flag / env deferral, default removal unchanged, signal-handler deferral,
  `abort` unchanged.
- `tests/test_implement_drive_worktree_cleanup.py` — driver removal after
  session exit (both terminal paths), dirty/non-terminal retention,
  already-absent no-op, failing removal, sweep.
- `skill/implement/tests/test_cleanup_worktree_action.py` — the `cleanup`
  action: deterministic removal through the shared boundaries, every
  retention gate, already-absent idempotence, refused removal reported,
  CLI surface and the ordering-contract docstring.

## Drive failure recovery: bounded finish attempts, reconciliation and reset

`implement.py drive` must terminate reliably and advance an epic even when a
**child's `finish`** keeps failing — a different failure path from a failed
child *session* (see the timeout section above), and the one that livelocked
epic `AH-0MV9DB68T002IROX` (SA-0MVLIZ33M009C5QY).

### The livelock this prevents

When a driven child session dies mid-work (timeout, host load), its worktree
is left dirty and its item non-terminal. `phase_parent` classifies the dirty
worktree as "has changes" and runs `implement.py finish <child>`; `finish`
fails on the abandoned WIP (build/tests red) and resets the item status to
`open` **but leaves the worktree dirty**. The next drive invocation repeats
the identical failing `finish`. Recorded evidence (2026-10-19): 29+ drive
runs, each exiting 1 after 600–890 s with `Failed to finish child
AH-0MVDV4PNZ004ZWOZ`, `sessions_spawned: 0`, `parent_advanced: false`.

### The recovery tiers

Once a `finishing_failed` parent report is seen, `phase_drive` **first
classifies** the failure with `classify_finish_failure` (see the
classification vocabulary below) before any retry accounting, then applies
the following tiers in order. Every tier is bounded and records its outcome
in `children_driven`. (Before the child loop — and therefore before any tier
runs — `phase_drive` also resolves and pre-validates the child-session model;
an unresolvable model stops the chain up front: see *Drive model resolution
and fast fail*.)

1. **Infrastructure retries — `--infra-retry-limit N`** (default `5`). A
   failure classified `infrastructure` — a transient refusal that
   self-clears: a concurrent session's local-`dev` fast-forward, a held
   main-checkout lock, a dropped push connection, a failed ancestry
   assertion — is retried on its **own** bounded budget, `infra_retries`
   (a counter distinct from `finish_attempts` below). Each retry waits the
   exponential backoff schedule `[2, 4, 8, 16, 30, 30, …]` seconds (2 s
   doubling, capped at 30 s, `_drive_infra_backoff_delay`) and re-runs
   `parent` **without spawning a session**; it records a `children_driven`
   entry with `result: "infra-retry"` (plus the classified `step`/`reason`)
   and a durable child comment naming the real failing step/reason. It
   **never** consumes the finish-attempt budget: a refusal that clears
   within the infra budget is absorbed there, and a spent budget falls
   through to the finish-attempt bound below with the failure evidence
   appended to the stopping message.

   The **same** per-child counter and budget also cover a *spawn-time*
   provider/model-resolution failure (SA-0MWLDZBTF004LJFP): when
   `_reconcile_spawn_failure` proves the child non-terminal and
   `classify_spawn_failure` classifies the spawn reason `infrastructure`
   (`SPAWN_INFRA_REASONS` matches the spawner reason, case-insensitively,
   against exactly four signatures — `No models match pattern` (an
   unservable `enabledModels` pattern), `No API key found for` (a missing
   provider credential), `finish_reason: error` (a transient
   `Provider finish_reason: error` — WL-0MWTZEDWG008YMGQ) and
   `the model reached its output token limit` (a model output-token
   truncation — Pi's reply was cut off mid-stream because the resolved
   model's `maxTokens` budget ran out, which a large multi-file slice can
   hit: raise `maxTokens` for the resolved child-session model in
   `~/.pi/agent/models.json` or the repo-tracked
   `.pi-config/agent/models.json` — RISE-0MXZYBWG00002MAO); a reason
   containing `timed out` is deliberately never reclassified, and every
   other reason is the fail-safe `unknown`), the driver
   re-spawns the **same** child in its **same** worktree after the same
   exponential backoff, **inside the same `drive` invocation** — the operator
   does not re-run `drive` to obtain the retry. That retry records
   `result: "infra-retry"` with `step: "spawn"`,
   the spawner `reason`, the `attempt` number, the extracted `provider`
   (absent for the provider-stream and truncation signatures, which name no
   provider) and a `message` naming the provider and model; it never
   creates a second worktree, never re-records spawn-failure evidence for an
   attempt that produced no work, and is charged to the infra budget rather
   than the `--max-child-sessions` bound. A truncation retry re-spawns in
   place, so the WIP the truncated attempt left in the worktree is preserved
   (the WIP-discarding reset-for-retry tier below is only reached from a
   `finishing_failed` path, never from a spawn retry). For a child whose
   worktree already holds its own WIP the retry records the **mid-work session
   death** in the worktree (`.worklog/session-died.json`, cleared by the next
   session's `phase_start`) and the re-run `parent` phase resumes the child on
   the implement-next path instead of routing the partial WIP to `finish`;
   without that, `finish` would run its gate on incomplete work and
   reset-for-retry would discard exactly the WIP the retry preserves. The same
   record keeps a budget-exhausted child resumable on the next drive. A child
   reconciled `completed-late` is never retried, and an unclassified spawn
   failure still hard-stops with `failed_child`. When the budget is spent the
   stopping message names the resolved child-session model and spells out
   the remedy (`classify_spawn_failure` carries it).

   **Large slices need a larger output budget.** The truncation signature
   above is retryable infrastructure, but retrying cannot enlarge a model's
   budget: if the resolved child-session model declares no `maxTokens`, Pi
   applies its 16384-token output default and a large multi-file slice can
   truncate on every attempt until the `--infra-retry-limit` budget is spent.
   Give the model a larger `maxTokens` in `~/.pi/agent/models.json` (or the
   repo-tracked `.pi-config/agent/models.json`) before driving a large
   slice; the budget-exhausted stopping message and the child's retry
   comment both name the `maxTokens` remedy and the resolved model.
2. **Bounded retry — `--finish-attempt-limit N`** (default: the
   `--max-child-sessions` value, so the default is one attempt and behaviour
   is unchanged from before this feature). Genuine failing finish executions
   (classified `gate` or `unknown`) are counted **per child** in
   `finish_attempts` (a counter distinct from the session-spawn attempts and
   from `infra_retries`). While the count is below the bound the loop
   re-runs `parent`, which retries the `finish`; the same child's failing
   `finish` is never executed beyond the bound within one drive invocation.
3. **Terminal reconciliation — `terminal-reconciled`.** When the bound is
   exhausted the child is re-fetched with a read-only `wl show` and
   classified with `_is_terminal_child` (status `completed`/`done`/
   `in_review`/`deleted`, or stage `in_review`). A child that reached a
   terminal state despite the failed finish (e.g. the push succeeded and a
   later gate step failed) is recorded as done (`result:
   "terminal-reconciled"`, never `failed`), an evidence comment is posted,
   and the loop continues to the next actionable child. It is **never**
   finished, reset or re-spawned. An unreadable child state fails closed
   (hard failure, no crash, no silent success).
3. **Reset for retry — `reset-for-retry`.** A genuinely non-terminal child is
   reset to a clean startable state so the livelock cannot repeat:
   - the child's **own** worktree is reset to the parent-branch HEAD with
     `git reset --hard <parent_branch>` followed by `git clean -fd`
     (`-fd` respects `.gitignore`, so the `node_modules` symlink survives);
   - the item status is set back to `open` through the shared
     `StatusLifecycle` path (`assignee=""`);
   - an audit comment on the child records the failure reason (with the
     classified failing `finish` step/reason when available), the failed
     finish-attempt count, the child's non-terminal state, the reset
     performed, and the **file list** the reset discarded (captured from the
     pre-reset `git status --porcelain` as `discarded_paths`) — abandoned WIP
     is never discarded silently;
   - the loop then continues, so the next iteration starts a **fresh
     session** for that child (session-attempt accounting is unchanged).

   **`reset-for-retry` is limited to uncommitted WIP** (parent AC4,
   LP-0MVWEP2VQ001NPRK). The preservation gate below refuses a worktree that
   carries commits, so the reset path is only ever reached for a worktree
   that had none; the guard `_reset_for_retry_violation` fails the chain
   closed if a reset result ever reports commits ahead (or a preserved tip)
   instead of recording a reset-for-retry entry. The comment therefore states
   explicitly that no commit was discarded and contains no commit-hash-shaped
   token (hash-like runs are redacted, the discarded path list stays
   verbatim), so a reader can never infer that a commit was thrown away. The
   per-child entry carries `discarded_paths` as observability.

   The reset runs **at most once per child per drive invocation**: a second
   exhaustion after a successful reset stops the chain (bounded and
   truthful) rather than resetting forever.

   **A published child never reaches the reset** (SA-0MXNMJ96N0018JV1): when
   the child's commit is already on `origin/<parent>`, `finish`'s red
   pre-lock verdict converges the item to `completed`/`in_review` instead of
   resetting it to `open`, so `_reconcile_finish_failure` classifies it
   terminal (`terminal-reconciled`) and no worktree reset runs over already
   published work.

### Isolation gates for the reset

`_reset_child_worktree` only ever touches the child's own worktree:

- the path must exist and be a **linked git worktree** (`.git` is a file) —
  a main checkout (`.git` directory) is refused outright;
- `git rev-parse --show-toplevel` inside the path must resolve to the path
  itself (a nested/shared path is refused);
- only `git reset --hard <parent_branch>` and `git clean -fd` run, and only
  inside that path — `git clean` is never run on a shared or main path;
- **a worktree that carries commits is refused** (see the preservation gate
  below), and a refused/failed reset leaves the hard failure in place and
  names the reason in `report["message"]`.

### Preservation gate: a commit-carrying worktree is never reset

Before any destructive command runs, `_reset_child_worktree` checks whether
its `HEAD` is ahead of the parent branch (`_worktree_ahead_of_parent`, a
tri-state result — an undecidable state is refused, never assumed safe). When
it is ahead, the tip is parked on `refs/wip/<child-id>` with `git update-ref`
and the reset is **refused**: no `git reset --hard` and no `git clean -fd`
run, so a committed slice can never be discarded by the recovery path. The
refusal is reported in `preserved_refs` (`{id, ref, commit}`), commented on
the child, and it stops the drive chain — spawning a session would race work
that was deliberately preserved. `refs/wip/<id>` is a fully qualified ref
outside `refs/heads/`, so it never appears in `git branch` or `git worktree
list` output. The ref is **not** cleaned up automatically: an operator who
has triaged the preserved slice removes it manually once its work has been
re-landed (or is known to be superseded):

```bash
git log --oneline -1 refs/wip/<child-id>   # inspect the preserved tip
git update-ref -d refs/wip/<child-id>      # delete the ref (manual cleanup)
```

Inspection is always read-only: `git rev-parse refs/wip/<child-id>` resolves
the parked commit and `git log -1 refs/wip/<child-id>` shows it. Deletion is
deliberately not performed by the recovery path — a preserved ref is the
only copy of a committed slice whose reset was refused, so automatic cleanup
could silently destroy work the operator has not yet recovered.

Marking the invariant complete: because the gate runs first, a successful
`_reset_child_worktree` result always carries `commits_ahead: 0`, so
`reset-for-retry` is only ever recorded for an uncommitted-only reset. The
drive path pins this with `_reset_for_retry_violation` and fails the chain
closed if a result ever reports commits ahead or a preserved tip.

### Model resolution fails fast

`phase_drive` resolves and pre-validates the child-session model **once,
before the child loop** — before any lock or spawn work (see *Drive model
resolution and fast fail*). An unresolvable model is a **permanent**
configuration defect, not a transient refusal: the pattern will not start
resolving on a retry. The refusal therefore returns before tier 1 is ever
reached, so it **never consumes the infrastructure-retry budget**
(`infra_retries` stays empty), spawns no session (`sessions_spawned: 0`) and
records no `children_driven` entry. Contrast a still-retryable
`Provider finish_reason: error`: that is a transient reply that may clear, so
it is charged to the same bounded budget (tier 1 above) until it does.

**Recovering from the refusal.** Set a concrete model, in one of two ways:

- set `IMPLEMENT_DRIVE_PROVIDER` **and** `IMPLEMENT_DRIVE_MODEL` (both
  together) to a concrete `provider/model` pair from the `Available
  providers:` list the refusal prints, then re-run
  `implement.py drive <parent>`; or
- remove the unservable pattern from `enabledModels` in the Pi settings the
  drive reads (the config-side fix is SA-0MWL5AL4B004X0FN), so the settings
  default resolves to exactly one catalogue entry, then re-run.

**Remove the pattern from the tracked config, not only the installed copy.**
`scripts/install_pi.sh` merges `.pi-config/agent/settings.json` into
`~/.pi/agent/settings.json`, and that merge **unions** the tracked
`enabledModels` patterns into the destination list — it preserves every
local-only pattern rather than replacing the file. Editing
`~/.pi/agent/settings.json` alone is therefore not durable: the next install
appends the tracked pattern again and the warning returns. The durable edit is
the tracked `.pi-config/agent/settings.json` (the prune that removed
`MunitoAI/*` is recorded in `.pi-config/agent/retired-models.json` under
`retiredEnabledModels`, and the merge helper prunes exactly the listed
patterns), followed by `scripts/install_pi.sh`. **To reverse it**, drop the
pattern from `retiredEnabledModels` in `.pi-config/agent/retired-models.json`
(and add it back to the tracked `enabledModels` if that is the intent), then
re-run `scripts/install_pi.sh` — the merge preserves local-only patterns, so a
re-added tracked pattern is unioned into the installed list again.

**Retrying the same command is futile.** The pattern has not changed, so the
next `drive` invocation refuses again in the same way, without spawning
anything — no number of retries makes an unservable `enabledModels` glob
resolve.

### Per-child outcomes (`children_driven`)

The `result` field distinguishes the three tiers (plus the pre-existing
values):

| `result` | Meaning |
|---|---|
| `infra-retry` | The child's `finish` was refused for a transient **infrastructure** reason; the loop retried `parent` on the separate `--infra-retry-limit` budget with backoff and no session spawn. Carries `step`, `reason`, `attempt` and the finish-failure `message`. Also emitted for a retried **spawn-time** provider failure, where `step` is `"spawn"`, `reason` is the spawner reason, `provider` is the extracted provider and `message` names the provider and model (see the recovery tiers above). |
| `finished` | The child's session exited successfully. |
| `terminal-reconciled` | The child's `finish` failed but the child was already terminal; recorded as done, the chain continues. Carries `status`, `stage`, `evidence` and `finish_attempts`. |
| `reset-for-retry` | The child was non-terminal after the finish bound; its worktree was reset to the parent-branch HEAD and its status set back to `open` for a fresh session. Carries `reset: true`, `status`, `stage`, `evidence`, `finish_attempts` and `discarded_paths` (the uncommitted files the reset removed — never a commit). |
| `completed-late` | Session timeout/exit after the child reached a terminal state (see the timeout section). |
| `finalised` | A stranded child was finalised via `--finalise-stranded`. |
| `failed` | The child is not terminal; the chain stops and `failed_child` is set. Carries `spawn_failure_recorded: true` when the driver recorded spawn-failure evidence in the child's worktree (see the spawn-failure section), so the next run recognises it as startable again. This row is reached **without** a spawn retry when the spawn reason is unclassified (`kind: "unknown"` — a traceback, a red gate, a timeout), or when `_reconcile_spawn_failure` already proved the child terminal (`completed-late`, never retried). Only an `infrastructure`-classified reason on a non-terminal child takes the `infra-retry` row. |

Additional report fields:

- `model_resolution` — the drive's single pre-spawn model-resolution verdict
  (`{resolved, source, pattern, error, available_providers}`), recorded before
  the child loop; `resolved: null` with an `error` is the fast-fail refusal and
  `skipped` marks a deferral to the spawner (no Pi executable). Each
  `children_driven` entry also carries the invocation's `resolved_model`
  (SA-0MWOVCA0Z006RPIP);
- `finish_failure` — the classified failing-`finish` payload
  (`{kind, step, reason, message, steps}`) carried on the **failing parent
  report** (`finishing_failed`); drive reads it from there and never parses
  prose (LP-0MVWEP1MM0097RAT AC5);
- `finish_attempts` — map of child id → failing `finish` executions observed
  (the finish-attempt bound accounting);
- `finish_attempt_limit` — the bound applied to this invocation;
- `infra_retries` — map of child id → infrastructure retries taken on the
  shared `--infra-retry-limit` budget. One counter per child across
  finish-refusals **and** spawn-time provider failures;
- `infra_retry_limit` — the infra-retry bound applied to this invocation;
- `preserved_refs` — list of `{id, ref, commit}` entries for commit-carrying
  worktrees parked on `refs/wip/<id>` (the reset was refused);
- `terminal_reconciled` — count of children recorded as done after a failed
  finish;
- `reset_for_retry` — count of children reset for a fresh session;
- `revalidated_children` — the pre-spawn re-validation verdicts, one entry per
  reported `next_child` (`{id, startable, action, status, stage, reason}` plus
  `blocking_ids` / `stale_block_ids` / `unvalidated` for a blocked child;
  SA-0MWFJSCPT005BO2R).

These additions are the full report-surface delta for the recovery work:
`finish_failure`, `infra_retries`, `infra_retry_limit` and `preserved_refs`
are new (the last three top-level on the drive report, the first on the
failing parent report), and every pre-existing key keeps its meaning and
type. There are no forward-looking keys: every documented field is emitted
by the shipped `phase_drive`, so a field the docs promise and the code does
not emit (or a result value that is not a shipped verdict) would fail the
doc↔code consistency test.

The human rendering uses a distinct `🕓` icon for `terminal-reconciled` and
`♻` for `reset-for-retry`, and prints the `Terminal-reconciled: N` / `Reset
for retry: N` counts. All additions are additive: the existing keys keep
their meaning and types.

### Finish-failure classification vocabulary

`phase_parent._run_finish` runs every `finish` subprocess with
`parse_on_failure=True` and annotates the parent report with
`finish_failure = classify_finish_failure(<parsed finish report>)` —
`{kind, step, reason, message, steps}` — before surfacing a failure. The `None`
sentinel is preserved: a failure (parsed report or not) still returns
`None` from `_run_finish`. The classifier resolves the failing
`(step, reason)` from the report's structured `steps` payload (precedence:
`full_suite_prelock` → `main_checkout_lock` → `main_checkout_guard` →
`local_dev_fast_forward` → `push` → `build` → `build_churn` → `tests` →
`ancestry_assertion` → `worktree_placement` → `diff`), never from
`report["message"]` prose — every
`finish` failure exit records a structured `steps` entry for this purpose.
`kind` is one of `infrastructure`, `gate`, `unknown`:

| `(step, reason)` | kind |
|---|---|
| `local_dev_fast_forward` + `local_dev_diverged` / `commit_not_based_on_remote_tip` / `fetch_failed` / `checkout_failed` / `no_remote_tracking_ref` / `git_step_timeout` | `infrastructure` |
| `main_checkout_lock` refusal (`lock_held`) | `infrastructure` |
| `main_checkout_guard` verdict `fail` | `infrastructure` |
| `push` + `timeout` / `connection_closed` / `transport` | `infrastructure` |
| `ancestry_assertion` + `ancestry_failed` | `infrastructure` |
| `tests` + `tests_failed` | `gate` |
| `build` + `build_failed` | `gate` |
| `push` + `post_rebase_build_failed` / `stale_shared_build` | `gate` |
| `build_churn` + any reason | `gate` |
| `full_suite_prelock` + any reason | `gate` |
| `worktree_placement` + any reason | `gate` |
| `diff` + `no_changes` | `gate` |
| anything else | `unknown` (never `infrastructure`) |

The vocabulary lives in `FINISH_INFRA_REFUSALS` / `FINISH_GATE_REFUSALS`
beside the emitters (`_fast_forward_local_dev_for_push`, `phase_finish`) in
`skill/implement/scripts/implement.py`; `classify_finish_failure` is the
single consumer. **Drift rule:** any new `_refuse` reason or failure exit the
shipped `finish` code emits must be added to the table in the same commit —
an unlisted pair still classifies as `unknown` (fail-safe, never
`infrastructure`), but it stays invisible to the operator unless listed. The
drive retry/`wip`-preservation semantics built on top of this vocabulary are
completed by sibling slices.

### Invariants

- **Terminal children are never touched.** The existing `skip-terminal`
  precedence in `_classify_child` runs before any worktree or finish
  handling, and neither the reconciliation nor the reset path can reach a
  terminal child (regression-covered).
- **Zero-work children are never finalised.** `_classify_child_worktree`
  refines `_has_worktree_changes` into the question `finish` actually needs:
  `work` (uncommitted non-state files or commits ahead referencing the item),
  `verification-only` (the state-file opt-in), `no-work` (a state-file-only
  dirty surface or non-attributable commits ahead), or `clean`. A `no-work`
  child is reported `action: "not-finalisable"` in `children_processed` plus a
  structured `not_finalisable_children` key, `finish` is never run for it,
  and the parent is not advanced (SA-0MW74IKJE008JXDQ). `finish`'s own no-op
  refusal remains the defence in depth for direct invocation.
- **`parent_advanced: false` always means real work remains** — a
  non-terminal, blocked, or not-finalisable (zero-work) child. The parent
  advances only when every child is terminal.
- **Session-per-child isolation, per-child worktree semantics and
  dependency-order driving are unchanged.**

### Tests

```bash
pytest -q tests/test_implement_drive_recovery.py tests/test_implement_drive.py
```

`tests/test_implement_drive_recovery.py` covers the finish-failure harness
(`DriveHarness`, `finishing_failed_report`), the terminal-child regression,
the bounded finish attempts, terminal reconciliation and the reset-for-retry
path (including a real in-repo git worktree fixture proving only the child's
worktree is reset).

The documentation contract is pinned separately by
`tests/test_implement_docs_drive_recovery.py` and
`skill/implement/tests/test_pane_drive_docs.py`: the documented report fields,
the model override variables, the resolution precedence and both spawner argv
shapes are compared with the shipped code, so a rename or a stale sentence
fails the suite.

### Reinstall after landing

The canonical source is this repository's `skill/implement/` tree
(`~/projects/SorraAgents/skill/implement/`). Once the change is on `dev`,
run `scripts/install_pi.sh` from the canonical checkout so the installed
runtime copy `~/.pi/agent/skills/implement/` matches it — the installed tree
is a generated copy that must **never be edited directly** (repository-
boundary rule): edit only the canonical `~/projects/SorraAgents/skill/implement/`
and reinstall. The runtime copy is refreshed on the next
`scripts/install_pi.sh` run, which is why a docs/code change to the
implement skill always follows this landing → reinstall order.

## Build step for repos without a build script

The `implement.py finish` build step (`run_build()`) is tolerant of repos
whose root `package.json` has no `build` script (e.g. Python-only projects):

- No `scripts.build` entry (or no root `package.json` at all) → the build
  step is **skipped** and reported as a no-op (`success: True`), so finish
  proceeds to tests → commit → push instead of aborting on `npm run build`
  exit 1 (`Missing script: "build"`). Malformed `package.json` also counts
  as "no build script" (fail-open — never block finish on a broken
  manifest).
- `scripts.build` present → `npm run build` runs unchanged; a real build
  failure still blocks finish.

The returned dict includes a `skipped` flag (True when the step was
bypassed) in addition to `success`/`stdout`/`stderr`/`exit_code`.

## Test step for repos without test tooling

The `implement.py finish` test step (`run_tests()`) is tolerant of repos
with no test tooling (e.g. bash-only repos, Unity projects without a
configured runner):

- No pytest suite (no pytest config markers/test files, or pytest not
  importable via `python3`), no `scripts.test` in the root `package.json`,
  and no repo-local runner → the test step is **skipped** and reported as
  a no-op (`success: True`, `skipped: True`), so finish proceeds to commit
  → push instead of aborting on ENOENT or `Missing script: "test"`.
- Suite resolution order (single source of truth, F2 AC4): the test
  skill's `full_suite_commands()` — `.pi/test-config.json` `suiteCommands`
  first (when declared it is the *primary* list and convention detection is
  skipped), then convention detection (pytest → node suite dirs →
  npm-test). This is the same order `skill/test/scripts/run_tests.py` uses,
  so the finish gate exercises the repo's real full suite instead of a
  pytest-first heuristic (WL-0MUL6LCE00042MB0).
- Legacy convention detection (`IMPLEMENT_TEST_COMMAND` env override →
  pytest → npm `test` script → repo-local runner (`run_tests.sh` /
  `run_unity_tests.sh` / `run_unity_tests.bat`) → Unity project
  (Unity-specific skip message) → generic skip) remains as the fallback
  when the test skill is unavailable (partial install) or resolves no
  suite. It preserves implement.py's superset support for repo-local
  runners and Unity projects that the test skill does not model.
- An explicitly-empty `suiteCommands: []` is authoritative: the test step
  is skipped (no convention fallback), matching the test skill.
- Repos WITH tooling are unaffected: every resolved command runs (through
  the run cache) and a real failure in any of them still blocks finish.
  Multiple resolved commands (a declared `suiteCommands` list, or pytest
  plus node suite dirs) are all run and combined into one result. Commands
  are the canonical quiet forms (`pytest -q -r a --disable-warnings` /
  `npm --silent test`, via `canonicalize_quiet_test_command`) so cached runs
  share the test skill's cache keys and count as full-suite evidence
  (SA-0MSN6FBFS006Z5QP).
- `IMPLEMENT_TEST_COMMAND` overrides detection entirely (per-repo test
  command, e.g. a Unity test runner invoked via a repo-local script).
- **Paced execution (SA-0MUKHCO02009EQFG):** every real suite execution
  triggered by `implement.py` (changed-scope on an ungated finish, full-scope
  on a gated dev/main finish — SA-0MXP8JKL6006U6W8; full-scope also remains
  supported by the library for fallbacks and direct callers) acquires the
  shared `"test"` semaphore from the test skill via `paced_runner`, before
  spawning. Cache hits never invoke the runner and so never consume a slot
  (parity with `run_tests.py`). A gated push's full-suite gate IS the finish
  gate (Step 3), resolved outside the lock and reused by Step 3b rather than
  executed twice (SA-0MVECQUGF0064U81, SA-0MXP8JKL6006U6W8). The ceiling and bounded
  wait come from `TEST_MAX_CONCURRENCY` / `TEST_LOCK_TIMEOUT`; on saturation
  the gate returns a clear failed result (logged with an actionable retry
  hint) and stores no cache entry, so a saturated host cannot be
  oversubscribed by concurrent finish gates. A test *inside* the spawned
  suite that invokes `run_tests.py` again is a nested run: its fixture sets
  `PI_SEMAPHORE_DIR` so it never queues behind the finish gate's own slot
  (SA-0MUY6U05F008RG86 — see
  [test-skill-reference.md](test-skill-reference.md#06-nested-run-isolation-sa-0muy6u05f008rg86)).

#### Changed-scope group union in the finish gate (SA-0MVEJIHIG003WTH9)

The finish gate does not pick one group. `_run_group_from_changed_files()`
asks the test skill's `changed_scope_selection()` for the change set and runs
the **union of every matched group**: the selector collects each matched
group's `commands` in sorted group-name order, unions in a file-level command
for any changed file outside the union of those groups' `paths`, and
de-duplicates the result with `_union_commands()`. The gate labels the run
`tooling="group:<name>"` for a single match and `tooling="group:<a>,<b>,…"`
(sorted) for several, so a finished run's verdict names exactly which suites
ran. A cross-skill change set (e.g. `skill/implement/**` plus
`skill/test/**`) therefore validates both suites locally instead of one
arbitrary pick; the previous single-group behaviour silently skipped the
other, so the push gate was the first place the omission surfaced.

The group union runs **before** the file-level changed-file → test-file
selector (`_run_changed_scope_selection`), because a group is a coarser but
still targeted scope. `None` from the group path (no groups declared, no
match, or the selector fails closed) falls through to the file-level
selector and finally the full suite, so a scoped gate never silently runs
nothing.

**Convergence with `run_tests.py --scope changed` (single source of truth).**
`_run_group_from_changed_files()` re-derives nothing: it calls the runner's
own `changed_scope_selection` (imported as `_changed_scope_selection`, the
same function object `run_tests.py --scope changed` uses, which in turn
derives its group set from `select_group_from_changed_files`). The finish
gate and the CLI therefore emit the **same command set for the same change
set** by construction, so a developer's scoped run and the gate's verdict can
never disagree (SA-0MWGB41O9003B3ZH, parent AC3). The union lives in one
place; a change to it is a change to both entry points. A partial or older
test-skill install that predates the union-aware selector has no `group`
field on the selection, so `getattr(selection, "group", None)` degrades to
the file-level path instead of raising mid-gate.

**Per-command timeout for an N-group run.** `timeoutPerCommand` is
deliberately *per command*, not a cumulative cap: a union of N groups runs N
command sets sequentially, so the gate's worst-case budget is
`N × timeoutPerCommand`. `run_tests.py` states both facts in its suite result
(`command_count` and `total_timeout_seconds`, rendered as
`commands=N total_timeout=…s` when `N > 1`), while the gate's fact fields
keep `configured_timeout` per command. A cumulative cap is never enforced
because it would truncate a legitimate multi-group run
(SA-0MWGB3MMZ006HX3D); an operator who sees a timeout raises
`timeoutPerCommand` with headroom over the green multi-group elapsed time.

#### Gate-failure diagnostics (WL-0MVGUT787000LNDG)

A failed changed-scope run is never reported as an empty `Failures:` block. `_adapt_guarded_result`
carries the guarded run's `notices`/`notice_codes` (slot contention,
command-not-found, suite timeout) and bounded `stdout`/`stderr` tails into
`phase_finish`'s message builder, which renders:

- **No free test slot** — classified on the stable `notice_code`
  (`slot_busy`), with a narrow legacy fallback on the slot-busy notice
  prefix only when there are no structured failures. The message says the
  gate *could not start* (an infrastructure condition, not a code failure)
  and suggests raising `TEST_LOCK_TIMEOUT` to wait longer.
- **Unparsed failures** (e.g. vitest output that no parser matches) — the
  command's output tail is included so the operator sees the actual error.
- **Structured failures** — unchanged: the first 20 failures are listed.

Genuine structured failures always win the classification, so a real test
failure is never misreported as (or retried as) an infrastructure
condition. The classification uses the stable notice codes exported by
`run_tests.py` (`NOTICE_SLOT_BUSY`, `NOTICE_COMMAND_NOT_FOUND`,
`NOTICE_SUITE_TIMEOUT`, `NOTICE_KILLED`, `NOTICE_UNPARSED_FAILURE`), never
string matching on the human-readable notice text.

**Timeout, kill and unparsed reasons (SA-0MVTET8KQ0031R6Z).** A red gate has
to answer one question before an operator (or an agent) acts: fix the code,
raise the timeout, treat the host as the problem, or read the output. The gate
therefore publishes one reason per condition, mapped from the runner's stable
codes:

| `reason` | Runner code | Meaning | Next action |
|----------|-------------|---------|-------------|
| `test_failure` | structured `failures` | Real failing tests. | Fix the code. Never treated as infrastructure. |
| `timeout` | `suite_timeout` | The suite exceeded `timeoutPerCommand` and was stopped. | Raise `timeoutPerCommand` in `.pi/test-config.json` with headroom over a green run's elapsed time, then re-run. |
| `killed` | `killed` (suite `returncode < 0`) | The child was signal-terminated (OOM kill, worker/supervisor crash) with no test result. | Treat as host/infrastructure: read the output tail, re-run; do not "fix" a test. |
| `unparsed` | `unparsed_failure` | The suite exited non-zero and no test failure could be parsed (bad flag, unloadable config, missing wrapper). Vitest's default reporter — browser mode included — is parsed, so a failing Vitest test is `test_failure`, not this. | Read the command and output tail; the command or its configuration is the problem. |
| `slot_contention` | `slot_busy` | No host test slot within the bounded wait. | Wait a staggered delay, or raise `TEST_LOCK_TIMEOUT`. The queue wait is reported separately from suite execution. |
| `infrastructure` | any other notice, or a live-repo mutation | Unattributable to a test, but explained by a notice. | Read the notices; the repo may have been mutated by a concurrent session. |
| `unknown` | — | Last resort: no structured failure, no notice and no executed command. | Re-run the suite with the test skill to obtain diagnostics. It is unreachable for a timed-out, killed or non-zero run. |

**Vitest frame fallback (SA-0MWDLPC3F005S9S2).** `test_failure` also wins when
the runner built **no** structured record but the gate's bounded output tail
(stderr first, then stdout — each already bounded by `_tail_text` at
`GATE_OUTPUT_TAIL_CHARS` = 1200 chars) carries a Vitest stack frame
(`❯ [<fn>] <file>:<line>:<col>`, matched by
`gate_reason.vitest_frame_location`): the 1200-char window can strip the `FAIL`
header and the `AssertionError:` line (for example a long README diff in the
assertion message), leaving the frame as the failure's only surviving signal —
such a non-zero run is classified `test_failure`, never `unparsed`
(RISE-0MW5JFQCU001YYQK). The fallback replaces **only** the `unparsed`
outcome: `timeout`, `killed`, `slot_contention` and `infrastructure` (including
a live-repo mutation) are decided first, so a frame that merely survived in the
tail can never reclassify them.

The deciding **fact fields** travel with the verdict — on `test_phase` in the
finish report and in the operator message under `Gate facts:` — so nothing has
to be re-derived from prose:

- `configured_timeout` — the `timeoutPerCommand` that was applied (seconds).
- `elapsed_seconds` — wall time of the command execution only; `null` (never
  `0`) when nothing ran (fully cached, or a slot wait expired before the
  spawn).
- `slot_wait_seconds` — the host test-slot queue wait, measured once by the
  pacer and **never** folded into `elapsed_seconds`; on a slot-busy result it
  is the elapsed bounded wait.
- `command` — the suite command that was run.
- `exit_code` / `signal` — the process exit code, with the terminating signal
  when the child was killed. An exit code is reported only when a suite
  actually reported one; the report-shape fallback is never presented as a
  fact.

Where a runner predates the `killed`/`unparsed_failure` codes the gate
classifies the *shape*: a negative per-suite `returncode` is `killed`, and a
positive one with no parsable failure is `unparsed`. The test skill's
failure-notice contract (fields, units and codes) is documented in
[test-skill-reference.md](test-skill-reference.md#notice-codes-stable-strings).

The returned dict includes `skipped` (bool) and `tooling` (str | None) in
addition to `success`/`stdout`/`stderr`/`exit_code`/`failures` — and, for a
guarded (test-skill) run, `notices`/`notice_codes` so callers can explain a
failure without any structured failures.

### Finish gate: testing the tree the commit produces (SA-0MVL2NH1G0094FA2)

The finish gate is `phase_finish`'s test step, and its contract is one
sentence: **a green gate must mean the suite passed on exactly the tree the
commit will produce**. Before F6/F7/F8 neither half of that sentence was true
— the suite ran against the loose working tree while `git_commit` staged
*after* the test step, and a top-level full-suite run could be served from a
cache entry recorded for a different state. The two properties below are only
meaningful together, and both are pinned by regression tests.

1. **The suite runs against the would-be-commit tree.** The pending change
   set is staged into a temporary copy of the index and exported as
   `GIT_INDEX_FILE`, so `git ls-files` guards (and any other tracked-file
   reader in the suite) see exactly what the commit will contain.
2. **The verdict is bound to that tree.** The cache key, the report's
   fingerprint and the completion comment all name the tree SHA of that
   staged index (`git write-tree`), never the loose working-tree state. A
   result can therefore not be attributed to a tree whose suite never ran.

> **The finish gate runs tests, not type-checks.** Every test runner in the
> framework (vitest, `node --test`, pytest) transpiles or interprets without
> type-checking, so a green changed-scope verdict says nothing about whether
> the tree compiles. Type-checking is asserted at the **release gate**:
> `merge-dev-to-main.sh` runs the repository's build (`scripts.build`) fatally
> on the merged tree (SA-0MWKQ5TXL005CLX5). Adding a type-check assertion to
> the `finish` gate itself is a separate work item — until then, a change that
> touches typed code should run the repo's own `build`/`typecheck` locally
> before finishing.

#### Gate semantics: the tested tree is the would-be-commit tree (SA-0MVQHVGFR006W8LG)

`phase_finish` delegates its test step to `run_gate_suite()`, which wraps
`run_tests()` in `would_be_commit_index()`:

- **Temporary index.** The real index is copied to
  `<git-dir>/implement-gate-*.index` (a missing real index is seeded with
  `git read-tree HEAD`), the change set is staged into the copy with
  `git add -A` under `GIT_INDEX_FILE`, and its tree SHA is computed with
  `git write-tree`. The real index and the working tree are not modified.
- **`GIT_INDEX_FILE` is exported for the suite.** Every child `git` command a
  test spawns inherits it, so tracked-file guards see the staged file set
  instead of the loose working tree. `GIT_INDEX_FILE` intentionally stays out
  of the test skill's repository-override scrub for this reason — the
  pass-through is itself pinned by `tests/test_git_index_file_env.py`
  (SA-0MVQHV9Y3001RNNW).
- **The real index receives the change set only on green.** `stage_tested_tree()`
  runs the same `git add -A` `git_commit` would run and asserts the real
  index's `git write-tree` equals the tested tree. A mismatch (a build step
  or concurrent writer changed files after the gate ran) unstages again,
  creates no commit, and returns an actionable drift message.
- **The temp index cannot be silently mutated.** After the suite,
  `verify_unchanged()` recomputes the temporary index's tree; a difference
  means a test staged into the inherited index, so the verdict is forced red
  with a `gate evidence invalid` notice instead of being attributed to a tree
  that was never tested.
- **The gate's own git commands act on the real index.** `run_cmd()` drops an
  ambient `GIT_INDEX_FILE` by default; only suite runners opt back in with
  `keep_git_index=True`, and the plumbing helper `_run_git_plumbing()` always
  selects its index explicitly (`index_file=…` sets it, `None` removes it).
- **Report.** `report["steps"]["would_be_commit"]` records the tested tree,
  the temporary index path, the real index path, the staged paths and
  `index_unchanged`; `report["steps"]["would_be_commit_assertion"]` records
  the real-index verification (`success`, `tree`, `expected`, `verified`).

**Finish gate scope — one suite execution per finish (SA-0MXP8JKL6006U6W8).**
The gate's scope is selected before it runs (`gate_scope` in
`phase_finish`, decided by `_prelock_full_suite_expected`):

- A push that will resolve the dev-push full-suite verdict in Step 3b
  (parent branch in `FULL_SUITE_GATE_BRANCHES`, no `TEST_SCOPE_SKIP` bypass,
  inside a git work tree — the same conditions as
  `_prelock_full_suite_skip_reason`) runs the gate with **`scope="full"`**.
  The full suite is a strict superset of any changed-scope subset and runs on
  the same would-be-commit tree, so Step 3b then **reuses** that verdict
  (`reuse_result`) instead of running every command again: each full-suite
  command executes at most once. `report["suite_execution"]` records the
  assertion (`each_full_suite_command_executed_at_most_once`), the counted
  `suite_runs`, the `gate_scope` and whether the pre-lock verdict was reused.
  Reuse is fail-closed: `_gate_result_bound_to_tree()` accepts a result only
  when it is a full-scope verdict whose `git_fingerprint` is this tree and
  whose `tree` is this worktree — and never a `skipped` interactive
  attempt; otherwise the resolver runs the suite as before.
- Every other finish (ungated parent branch, explicit bypass, no git work
  tree) keeps the fast **`scope="changed"`** gate and skips Step 3b — so an
  ungated finish never runs zero tests.

The **full** suite is still the dev-push integration gate's verdict — the
pre-push hook's `run_tests.py --scope full` serves the tree-bound cache entry
the finish gate wrote, and the ship release gate re-runs it on the merged
dev→main tree (SA-0MVECQUGF0064U81). The tree-binding contract applies to
either scope.

**Repeat finish (no diff, already pushed) and the full-scope fallback
(SA-0MW0V9PEP004EJYV).** Re-running `finish` on a clean, fully-committed
worktree (the documented recovery path after a failed push) leaves the
changed-scope selector with nothing to select: with no changed files, group
selection and the changed-file → test-file selector both come back empty and
`run_tests()` falls back to the **full** suite — still tree-bound, still run
inside `would_be_commit_index()`. Three properties make that repeat finish
converge instead of failing the gate:

- **The full-scope fallback is served from the dev-push tree entry.** The
  pre-push hook's `run_tests.py --scope full --gate-commit <sha>` records its
  green verdict under `fingerprint_kind="tree"` keyed on the pushed commit's
  tree (SA-0MW7C6AYO0062GJB). A repeat finish fingerprints the same tree — on
  a clean worktree the would-be-commit tree *is* the pushed commit's tree — so
  the full-scope fallback's cache lookup hits that entry (same command, same
  tree namespace, within TTL) and the suite is **not** re-executed. No entry
  (or an expired one) genuinely re-runs the full suite and still converges;
  the reuse is an optimisation, never a prerequisite.
- **No test may stage into the inherited index.** The suite runs under the
  gate's exported `GIT_INDEX_FILE`, and a fixture that honours it would trip
  `verify_unchanged()` → `gate evidence invalid` (the observed failure on a
  fresh repeat run). The repo-root `conftest.py`'s autouse `IndexWatch` names
  the offending test; the fixture rule is `shared.git_sandbox.run_git` /
  `fixture_git_env` (see `docs/dev/test-isolation.md` §9.7).
- **The terminal read-back proves convergence.** The no-op push (branch
  already on `dev`) still runs the post-push verification and `finish`
  persists `completed`/`in_review` exactly like the push-with-diff path — see
  [Terminal-status read-back](#terminal-status-read-back-no-op-push-guarantee-osl-0mvme1pi5005wu58)
  below. Regression coverage:
  `skill/implement/tests/test_finish_repeat_no_diff_cache.py` (cache-hit
  repeat finish, fresh-run repeat finish, index unchanged).

#### Cached-red finish fail-fast and infrastructure verdicts (SA-0MY305LUY004GLJL)

An explicit `finish` retry on an unchanged tree whose full-suite verdict is
already cached **red** refuses immediately — no refactor, no build, no suite
execution, no commit, no push and no work-item status change — instead of
silently replaying the cached red as a fresh attempt:

- **Detection.** Before Step 1, `_cached_red_finish_refusal()` computes the
  would-be-commit tree (a temporary index, the same tree the gate would test)
  and queries the run cache for each resolved full-suite command with
  `fingerprint_kind="tree"`. Only a non-zero, `scope="full"`, deterministic
  (non-infrastructure) entry for that exact tree counts; a changed tree or a
  red past the failed-run TTL misses and the finish proceeds normally.
- **Report surface.** The refusal sets `report["success"] = false`, names the
  tree, command, exit code and cache age in `report["message"]`, and records
  them under `report["steps"]["cached_red_refusal"]`; the message names both
  override spellings.
- **Overrides.** `finish --no-cache` and `finish --force-rerun` are one
  argparse option (`dest="no_cache"`, exposed as `phase_finish(...,
  no_cache=True)`). It skips the cached-red refusal and bypasses the run cache
  for the whole finish — a finish-scoped `contextvars` flag
  (`_FINISH_CACHE_BYPASS`) rather than a new argument, because `run_gate_suite`
  keeps its boundary signature — so the gate suite really executes and the
  attempt records `cached: false` (confirmed by
  `skill/implement/tests/test_finish_cached_red_refusal.py`).
- **Infrastructure failures are never deterministic reds.** A gate failure the
  shared `_gate_failure_kind` seam classifies as infrastructure
  (`slot_contention` / `timeout` / `killed` / `infrastructure` —
  `GATE_INFRASTRUCTURE_KINDS`) is neither stored nor served as a red verdict
  for the tree. The finish path passes `_is_infrastructure_command_outcome`
  into `run_cached(infrastructure_classifier=...)` (direct runner) and
  `guarded_run_all` (delegated runner, threaded to `run_suite` → `run_cached`):
  such a result writes no tree, change-set or command-closure entry, and a
  cached infrastructure failure for the requested key is a cache miss, so the
  suite re-executes instead of replaying a non-verdict. `None` (every
  pre-existing caller) keeps the cache semantics byte-for-byte unchanged.
  Classification mirrors the adapted gate result: `_raw_outcome_gate_result`
  parses failures with the same retry-aware parser the aggregate result uses,
  so a signal-killed run that printed structured failures is still a test
  failure.

#### Verdict provenance (SA-0MVQHVJEX0071R7G)

Every finish-gate verdict is self-describing. Each entry of
`report["steps"]["tests"]` (one per gate attempt) records:

| Key | Meaning |
| --- | --- |
| `attempt` | 1-based attempt number. |
| `success` | The attempt's verdict. |
| `failures` | Structured failures reported by the suite (empty on green). |
| `skipped` | `true` only when a human chose `skip` in the interactive fix loop. |
| `tooling` | Suite tooling that ran (`"suite"`, a legacy runner name, or `null`). |
| `scope` | `"full"` on a gated dev/main finish (the single execution — Step 3b reuses the verdict) and `"changed"` on an ungated / bypassed finish (SA-0MXP8JKL6006U6W8). |
| `tree` | Absolute path of the worktree the suite ran in (`.resolve()`d). |
| `git_fingerprint` | The **would-be-commit tree** SHA (`git write-tree` of the staged temporary index) the verdict is bound to — not the loose working-tree state. `null` outside a git work tree. |
| `cached` | `true` only when the whole verdict was served from the per-repo test cache. |
| `cache_entry` | Present only for a cache-served verdict: the served entry's `command`, `completed_at` (epoch float), `scope` and `fingerprint_kind`. |
| `composed_engine` | The composition the suite ran against: per submodule the resolved checkout commit, the gitlink the would-be-commit tree records (`source`), and whether they match (SA-0MVZE164P0048306 AC4). `null` outside a git work tree. |

A cached green is accepted only when its fingerprint is the would-be-commit
tree's fingerprint: `run_gate_suite()` passes the temporary index's tree SHA
into `run_tests(..., fingerprint=...)`, which keys the lookup with
`fingerprint_kind="tree"` (SA-0MVQHVHXI007PQAB, contract documented in
[test-skill-reference.md](test-skill-reference.md)). An entry recorded for a
loose worktree state, for another tree, or without the provenance metadata is
a miss, so the suite runs and the fresh verdict is recorded for the gate's
tree — no green verdict can exist for a state whose suite never ran.

`report["steps"]["would_be_commit"]` records the same tree (plus the temp
index path, the staged paths and `index_unchanged`), so the report can be read
against the cache independently of the attempt list.

**The completion comment carries the same provenance.** After a successful
push the comment posted on the work item includes a *Test gate verdict* block
— tree, fingerprint, cached flag and (for a cache-served verdict) the cache
entry's command, completion time, scope and fingerprint kind, plus the attempt
count when the interactive fix loop re-ran — so an operator reading only the
work item can attribute the accepted green.

#### Abort behaviour: a failed gate leaves no trace (SA-0MVQHVCRE0070YO6)

Every non-green exit — a failing suite, an abort in the interactive fix loop,
an exception escaping the gate, or a signal — leaves the repository exactly as
the gate found it:

- **No commit.** `HEAD` is unchanged: `git_commit` and the real-index staging
  (`stage_tested_tree()`) only run after a green verdict.
- **No residual staging.** The real index is byte-identical to its pre-gate
  state and `git diff --cached --quiet` holds; the change set lives only in
  the temporary index while the gate runs. A tree-drift mismatch reverses the
  staging it just performed with `git reset --quiet`.
- **The working tree is untouched.** No gate path writes a file.
- **The temporary index is removed on every exit path.** The staging context
  manager's `finally` and the SIGTERM/SIGINT handler share
  `_remove_gate_index()`, which deletes the index (and any `*.lock`) and also
  restores any previously exported `GIT_INDEX_FILE` value. The abort
  regression module (`skill/implement/tests/test_finish_gate_abort.py`) proves
  this from two independent detectors — the path the suite actually observed,
  and index-shaped artefacts in the git directory and an isolated `TMPDIR`.
- **A mutated temporary index is a red verdict, not an abort.** If a test
  stages into the inherited index, the gate reports `gate evidence invalid`
  and the temp index is still removed; the refusal message names the remedy
  (`shared.git_sandbox.fixture_git_env()` for fixture git commands).

The work item is reset to `open` on a failed gate (`StatusLifecycle` abort
semantics), so a red gate never leaves a stranded `in_progress` item.

#### Single-execution guarantee (SA-0MVL2NH1G0094FA2 AC5, SA-0MXP8JKL6006U6W8)

A clean change set costs exactly **one** suite execution per gate verdict:

- `phase_finish` calls `run_gate_suite()` once, then `stage_tested_tree()`, then
  commits. There is no second, duplicate run. On a gated push the gate itself
  runs `scope="full"` and the pre-lock dev-push verdict (Step 3b) **reuses**
  that tree-bound result (`reused: true`) instead of running the suite a
  second time; the pre-push hook then serves the cache entry the gate wrote.
  `report["suite_execution"]` asserts the invariant
  (`each_full_suite_command_executed_at_most_once`, `suite_runs`, `gate_scope`,
  `prelock_reused_gate_verdict`). On an ungated path the changed-scope gate is
  the single execution. Either way the verdict is bound to the would-be-commit
  tree and resolved before the main-checkout lock
  (SA-0MWFJS3820032YB4).
- A **cache-served** verdict is served, not produced: the suite does not run a
  second time, and the attempt is recorded with `cached: true` plus the served
  entry's metadata so the reuse is visible rather than implicit.
- A further execution happens only after a **failure**, and only in the
  interactive fix loop (`Enter` to re-run, up to the retry bound,
  `--max-retry`). Non-interactive (JSON) runs report the failing attempt and
  return without re-running. Each attempt appends its own provenance record.
- A `skip` chosen in the interactive fix loop marks that attempt
  `skipped: true`; it does not spawn another suite execution.

#### No default bypass (SA-0MVL2NH1G0094FA2 constraints)

The gate has no environment-variable or default bypass: there is no
`TEST_SCOPE_SKIP`-style switch, and `implement.py` exposes no “skip the test
step” setting. The only ways past a failing gate are (a) fixing the failures
and re-running (the fix loop), or (b) a **human** typing `skip` at the
interactive prompt, which is recorded in the report as
`report["steps"]["tests"][-1]["skipped"] = true`. Neither weakens the overall
contract: the **dev-push pre-push hook and the ship release gate run the full
suite independently**, so a skipped or stale finish gate can never land a red
tree on `dev` and still be reported as a verified release.

Guard ownership (`LIVE_REPO_GUARD_ACTIVE`) and the nested-run stand-down
contract are unchanged by tree binding: the suite still runs through
`guarded_run_all()` and consumes a host-wide test slot exactly as documented
above.

#### Fail-soft outside a git work tree (SA-0MVVKJGKP003QVNM)

Staging a would-be-commit tree needs a repository, so the gate first checks
`git rev-parse --is-inside-work-tree`. Outside a work tree there is no commit
tree to attribute a verdict to: the suite then runs plainly (no temp index,
no `GIT_INDEX_FILE`) and `report["steps"]["would_be_commit"]` records
`available: false` with the stable `reason: "not_a_git_worktree"` and a
`notice`. `phase_finish` records
`report["steps"]["would_be_commit_assertion"]["skipped"] = true` instead of
running `stage_tested_tree()` and logs a warning. Every real finish runs
inside a worktree, so the tree-verification guarantee above is unchanged in
production; the degradation exists so a stubbed finish harness (or any
non-repository caller) is not refused before the suite runs.

#### Harness contract for `phase_finish`

A harness that drives `phase_finish` from a bare temp directory should stub
**both** gate seams in addition to `run_tests`, so the outcome never depends on
the absence of a repository and the `would_be_commit` /
`would_be_commit_assertion` report fields keep describing a real staged tree:

- `implement.run_gate_suite` → `(tests_result, gate_summary)`, where
  `gate_summary` carries `tree` and `index_unchanged=True`;
- `implement.stage_tested_tree` →
  `{"success": True, "tree": <tested tree>, "expected": <same tree>}`.

Stubbing only `run_tests` leaves the real temp-index staging to run against a
non-git directory whenever the fail-soft path does not apply (or is later
tightened), which fails the harness for reasons unrelated to the behaviour
under test (SA-0MVVX85KW001ZHE7).

Harnesses that run **fixture** git commands must pass
`shared.git_sandbox.fixture_git_env()`: the gate exports its temporary index as
`GIT_INDEX_FILE`, so an ambient index would redirect the fixture's
`git add`/`commit` into the gate's index — invalidating the verdict with the
"gate evidence invalid" notice *and* corrupting the fixture's own state
(`tests/test_implement_finish_local_parent_branch.py`). The gate's staging
behaviour itself is covered by `skill/implement/tests/test_finish_gate_*.py`,
so the harness stubs do not duplicate core coverage.

### Build-originated composition churn (SA-0MVZE164P0048306)

A build may legitimately change the engine composition it is built against.
In a game repo `npm run build` starts with `npm run engine:sync`, which — when
the tracked engine branch tip has advanced past the worktree's pin — runs
`git submodule update --remote core`, rewrites `configs/engine-pin.json` and
stages the pin **plus** the `core` gitlink. Left alone, `git_commit`'s blanket
`git add -A` then commits that engine bump: an engine change the item never
originated, sitting in a commit whose subject describes unrelated work.

The finish gate therefore runs a **churn stage between the build and the
gate** (`_exclude_build_originated_churn`, reported under
`steps.build_churn`):

1. **Baseline before the build.** `_build_churn_baseline()` snapshots the
tracked dirty set (a per-path state token: the blob hash of a regular file,
the checked-out commit of a submodule) and `HEAD`'s gitlinks immediately
before `run_build`. Refactor edits are already in that snapshot, so they count
as the item's own change.
2. **Restore what the build produced.** After the build, a path that was
**clean before the build** and is dirty after it is build-originated. It is
restored to the pre-build `HEAD` state: files with
`git checkout HEAD -- <path>`, gitlinks with `git reset HEAD -- <path>` **and**
a submodule `checkout --detach <recorded gitlink>` — the second half is what
makes the *tested* composition equal the *committed* one rather than leaving
the suite on the advanced engine.
3. **The exclusion is conditional on origin, never an ignore list.** A
pin/gitlink that is already part of the item's change set before the build is
preserved untouched, and a path the item had already modified that the build
rewrote further is reported as `item_modified_during_build` and **never**
restored — rolling it back would discard the item's own work.
4. **Unrestorable churn fails closed.** A gitlink that cannot be restored (for
example a submodule whose worktree carries local modifications: the checkout
refuses instead of discarding them) leaves `restore_failed` non-empty, so
finish refuses with an actionable message, resets the item to `open` and
creates no commit. Churn is never force-discarded and never silently
committed.

Report shape (`report["steps"]["build_churn"]`):

| Key | Meaning |
| --- | --- |
| `baseline_dirty_paths` | The item's own change set, as snapshotted before the build. |
| `build_originated` | Paths clean before the build and dirty after it. |
| `item_modified_during_build` | Paths the item had already modified **and** the build touched further — always kept. |
| `restored` | `[{path, kind, restored, commit?}]` — the churn actually undone (`kind` is `file` or `submodule`). |
| `excluded_from_commit` | Paths restored, therefore absent from the item's commit. |
| `left_in_place` | Build-originated paths that have no `HEAD` state to restore (e.g. a gitlink the build added). |
| `restore_failed` | Paths that could not be restored — non-empty means finish refuses (`reason: "restore_failed"`, classified as a `gate` failure). |
| `composed_engine` | The resolved composition after the stage, compared against `HEAD` (`source: "HEAD"`). |

Two path families are outside this stage by design: untracked build output
(`git diff HEAD` sees tracked state only) and the finish run's own bookkeeping
surface (`.worklog/` — `wl` comments, status and cache writes are never
composition, so a concurrent bookkeeping write is never mistaken for build
churn and restored).

#### Refactor-revert report (SA-0MXAHB7AE002Z12X)

The optional refactor step runs before the build and stays **advisory**
(report-only): its `success` semantics are unchanged and no new abort source
is introduced. To make a reverted change visible rather than silent, `finish`
snapshots the session-authored change set immediately **before** the refactor
step (`_session_change_baseline`) and compares it afterwards
(`_detect_refactor_reverts`). The snapshot covers tracked dirty paths
(`_tracked_dirty_paths`) plus untracked files from the change set
(`_worktree_change_set_paths`), each fingerprinted with `_path_state_token`;
`.worklog/` bookkeeping stays excluded.

Report shape (`report["steps"]["refactor"]`, alongside the refactor step's own
`success`/`report` payload):

| Key | Meaning |
| --- | --- |
| `reverted_paths` | Tracked paths dirty before the refactor step and clean/`HEAD` after it (restored or reverted). |
| `changed_paths` | Tracked paths still dirty whose content token changed (modified, not reverted). |
| `removed_untracked` | Untracked session files the refactor step deleted. |

When the commit gate would otherwise refuse `no_commit_no_signal` and the
refactor step reverted or removed session-authored paths, those paths are
named in `report["steps"]["commit"]["refactor_reverted_paths"]`, in the
refusal message and in the work log refusal comment (a
`- Refactor step reverted/removed session paths: <paths>` line), so the
revert is never silent.

#### The composed engine SHA in every verdict (SA-0MVZE164P0048306 AC4)

`_composed_engine_state()` resolves, for every gitlink recorded by the tree
under test, the commit the submodule **checkout** is actually at — the
composed engine the suite ran against — and compares it with the gitlink that
tree records. Each gate attempt (`report["steps"]["tests"][*]`) therefore
carries `composed_engine`, alongside `tree` and `git_fingerprint`:

```json
{"composition": "submodules",
 "submodules": [{"submodule": "core", "commit": "c86808c6…",
                 "recorded_gitlink": "c86808c6…",
                 "source": "would-be-commit tree",
                 "matches_recorded": true}]}
```

`source` is `would-be-commit tree` for a gate attempt (the gitlinks of the
temporary index's `git write-tree`, so `matches_recorded` is exactly the
"tested composition equals committed composition" check) and `HEAD` for the
pre-gate churn stage. `report["steps"]["would_be_commit"]` carries the same
block, and the completion comment gains a
`- Composed engine: core@<sha> (recorded gitlink <sha> in <source>, match: <bool>)`
line (or `none` when the tree records no submodule composition), so the green
is attributable to a specific engine composition from the work item alone.

The cache key is **not** touched: `compute_git_state` still fingerprints the
pin/gitlink content, so a green entry recorded against a different engine is
never served (the rejected remedy B). `engine:sync` keeps running on dev
builds and the release path keeps using `engine:verify` (the rejected remedy
C); the pin/gitlink pair restored here is the pre-build pair, which was
coherent, so the pair stays coherent either way.

### Engine lag on a failed build (SA-0MW06FLFR009F0P4)

`npm run build` in a game repo runs `engine:sync` **first**, so a build can
advance `./core` to the tracked-branch tip and rewrite the pin — and *then*
fail, because the item's source predates a breaking engine API change (the
reproduced `hasChoices`/`isChoice` rename). The advance used to be invisible:
the failure comment posted only `build_result["stderr"][:500]`, while
`engine:sync` reports the advance (`engine:sync: core updated <from> → <to>`)
and the pin rewrite on **stdout**. The data was already there, unused on the
failure path: `_build_churn_baseline()` records the pre-build gitlink (the
item's pin) and the submodule checkout `HEAD` is the engine the build actually
compiled against.

`_engine_lag()` compares the two and reports the result **additively**:
nothing is restored, staged or committed, the churn exclusion above is
unchanged, and `compute_git_state()` is untouched (the cache key is not
relaxed). The field is present only on the build-failure path, in the
returned report and in the printed JSON
(`report["steps"]["build"]["engine_lag"]`):

| Key | Meaning |
| --- | --- |
| `submodules` | One entry per gitlink the pre-build `HEAD` recorded (empty for a repo with no submodule). |
| `submodules[].submodule` | Repository-relative submodule path (e.g. `core`). |
| `submodules[].pinned_sha` | The composition staged at build start — the item's own pin when it changed the composition itself, else the committed gitlink — so an item-originated composition change is never reported as a build advance. |
| `submodules[].composed_sha` | The submodule checkout `HEAD` the failed build compiled against (`null` when it cannot be resolved). |
| `submodules[].advanced` | `true` only when the checkout differs from the pin. |
| `advanced` | `true` when any submodule advanced. |

An advance adds one diagnosis line per advanced submodule plus the
`engine:sync` lines found in stdout (at most 20), and the comment reproduces
the tail of **both** streams:

```
Build failed during finish phase (exit code 2).

**Engine advanced past the item's pin during the build.** The compile errors
below may come from engine APIs this item predates:
- core: build ran against engine 2305f888…; the item pinned 21bedf7a… — the advance is not part of this item's commit

**engine:sync output**
engine:sync: core updated 21bedf7a8c → 2305f888d0

**stdout (tail)**
…

**stderr (tail)**
…
```

When nothing advanced — or the repo records no submodule — `advanced: false`
and the comment carries **no** engine section: finish behaves exactly as
before. A build with no `engine:sync` output at all (Python-only repo, skipped
build, a sync failing before it prints) is handled without error, because the
lag is derived from git state rather than parsed output.

### Worktree submodule re-sync (RISE-0MX62RNN4006XX1M)

`git rebase` rewrites the superproject tree but never touches a submodule
working tree, and `start` reuses a resumed worktree as-is. Submodule
**initialisation** (`_ensure_submodules`) is best-effort and silent: it repairs
an existing checkout only when the recorded commit is reachable from the
submodule's refs, and a failure is a log warning that names nothing. A worktree
forked from a `dev` where `core` was at `6457a8f5`, rebased onto a `dev` that
records `core` at `8b8261c9`, therefore kept `core` at `6457a8f5` while `HEAD`
recorded `8b8261c9`. The dev-push full suite then measured stale engine code
and redded deterministically — a false red, since the committed tree was
correct.

One re-sync entry point serves both tree-rewriting paths
(`_sync_submodule_worktrees`):

- `phase_start` (through `_phase_start_locked`, after `_ensure_submodules`),
  on a created **and** a resumed worktree — the resume path reuses the tree
  without any refresh, which is exactly where a stale checkout survives;
- `_recover_non_fast_forward_push`, immediately after the recovery rebase and
  **before** the post-rebase rebuild, so the build's churn baseline already
  sees the committed composition (a stale checkout read afterwards would look
  like the item's own change and be preserved).

Path selection comes from the gitlinks in `HEAD` (plus the current index),
never from a hard-coded `core` path, so a repo may compose any number of
submodules. The checkout move reuses `_restore_build_churn_path` — the same
seam the build-churn stage uses — so there is no parallel checkout mechanism,
and it never fetches by bare SHA (that fails against this project's `file://`
core remote): `git submodule update --init --checkout` resolves the recorded
commit from reachable refs.

The re-sync is **fail-open and loud**: an unreachable submodule never fails a
phase that would otherwise succeed (the initialisation contract), and a
submodule carrying its own uncommitted changes is *never* force-cleaned. Every
mismatch is posted as a work-item comment naming the submodule path, the
gitlink `HEAD` records and the commit actually checked out (log `ERROR` when
it could not be repaired, `WARNING` when it was), so the staleness can never
hide behind an opaque suite failure again. The report records the same facts
at `steps.submodules.sync` (start) and `steps.push.submodule_sync` (finish
recovery rebase).

## Push timeout (SA-0MUH9R74O002MQDU, bounded and retried by SA-0MXTNAMB4004TOD0)

`implement.py finish` pushes to `dev` via `git_push_to_dev()`.  The push
timeout is resolved from `.pi/test-config.json` (`pushTimeoutSeconds`) via
`_resolve_push_timeout()`, defaulting to `DEFAULT_PUSH_TIMEOUT` (600 s) when
absent.  It is deliberately **decoupled** from `timeoutPerCommand` — that key
sizes the pre-push full-suite gate (5400 s in this repo), so reusing it let one
blackholed SSH connection hold `.worklog/locks/main-checkout.lock` for ~90
minutes while concurrent `finish` runs gave up after 15 (the 2026-12-25
incident, SA-0MXSCV3JP005PSMZ).  An explicit `timeout=` argument still wins.

The push is spawned in its own process group (`start_new_session=True`) so that
a `TimeoutExpired` kills the entire tree (including the pre-push hook's
`run_tests.py` child) via `os.killpg()`.  This prevents orphaned hook
processes from surviving and deadlocking subsequent push attempts.

A timed-out attempt is then **retried** on the same bounded budget as a
transient transport close (jittered `_push_transport_backoff()`, identical
argv/cwd/env, `_push_retry_sleep()` seam) up to `PUSH_RETRY_MAX_ATTEMPTS`, so
one flaky connection never costs a `finish`.  `PushTimeoutError` (subclass of
`RuntimeError`) is raised only once the attempts are exhausted, carrying:

- `commit_hash` — the local commit that was created
- `branch` — the feature branch name
- `timeout` — the resolved push timeout value
- `attempts` — the number of attempts made (the exhausted budget)

`phase_finish` catches this error, posts a manual-push comment on the work
item, and re-raises as a `RuntimeError`.  The outer `RuntimeError` handler
resets status to `open` and reports the error; the commit and branch remain
intact for manual recovery.

Recovery from the manual-push comment:

```bash
git push origin <branch>:refs/heads/dev
```

### Dev-push child lifetime (SA-0MX4SKIZG003082B)

`start_new_session=True` keeps the push tree killable on timeout, but a
detached child must never outlive its `finish`. On 2026-11-20 a `finish` that
exited left its `git push origin <branch>:refs/heads/dev` child orphaned to
PID 1, running the pre-push `run_tests.py --scope full` against the worktree
and contributing a false `reason: infrastructure` red gate.

`git_push_to_dev()` therefore registers the push child in
`_live_push_children` for the window in which it is in flight;
`_terminate_push_child()` / `_terminate_live_push_children()` kill the child's
process group (SIGKILL) and reap it, always unregistering the handle. The
sweep runs on every exit path:

- in `git_push_to_dev()` when `communicate()` returns (the child has exited
  and been reaped), on a timeout (`PushTimeoutError`), and on any other
  exception raised while the child is in flight;
- in `phase_finish()`'s `finally`, covering success, classified aborts and
  unexpected exceptions;
- in `_handle_signal_cleanup()` (SIGINT/SIGTERM), before any worktree
  teardown;
- at interpreter exit (`atexit`).

Python-level sweeps cannot run when `finish` is killed with SIGKILL, so the
push child is additionally bound to its parent at the kernel level: its
`preexec_fn` arms `PR_SET_PDEATHSIG(SIGKILL)` (Linux; a parent-death signal is
cleared across `fork`) and forks a small guardian into the push child's
session. When `git push` dies — including via that parent-death signal — the
guardian kills the push's process group, so the pre-push hook's `run_tests.py`
tree cannot keep running the full suite against a `finish` that is gone. A
`finish` that dies before the signal is armed is caught by an explicit
`getppid()` check, and the guardian polls `getppid()` as a portable fallback.

Everything else about the push is unchanged: the pre-push full-suite gate,
the push timeout, post-push verification and the lost-race
rebuild-before-retry path behave as before, and the pre-push hook itself is
not modified. Pinned by
`skill/implement/tests/test_finish_push_child_lifetime.py`.

### Push transport retry (SA-0MVSJX5HS002DJHI AC4, SA-0MW22SEMV00230O5 AC1)

A transient transport close — `Connection to <host> closed by remote host`,
`Connection reset by peer`, `remote end hung up unexpectedly` or
`kex_exchange_identification` — used to abort an otherwise-green push with no
retry. `git_push_to_dev()` now retries those stderr patterns up to
`PUSH_RETRY_MAX_ATTEMPTS = 3` attempts (the initial push plus two retries)
with jittered exponential backoff (`PUSH_RETRY_BASE_SECONDS = 2.0`, doubling,
capped at `PUSH_RETRY_CAP_SECONDS = 30.0`, +/-25% jitter).

**AC1 — auth/transport is infrastructure, never a bare push failure.** The
classifier (`classify_push_failure`) extends the retryable set to the
concurrent-run failures observed under multiple agent sessions:
`Permission denied (publickey)`, `Could not read from remote repository`,
`Connection reset` / `Connection timed out`, and a remote `Internal Server
Error`. All are treated as transient transport — a fresh key handshake per
connection (no `SSH_AUTH_SOCK`), a connect timeout/reset or a GitHub-side 5xx
— retried on the bounded budget with backoff, and reported on exhaustion as
`reason: transport` (infrastructure, on the drive classifier's infra
allow-list). Branch-policy rejections (`GH006`), hook declines and
non-fast-forward errors are deliberately **not** in the retryable set: those
are content conditions that retrying cannot fix (`classify_push_failure`
returns `content`, a hard stop).

- **Same cwd, same argv:** the retry re-runs the identical
  `git push origin <branch>:refs/heads/dev` from the same checkout, so the
  pre-push gate runs again against the same tree and serves its cached
  full-suite entry — N transport retries never mean N full suites (AC6).
  Nothing bypasses the gate.
- **Everything else fails as before:** branch-policy refusals and a
  non-fast-forward rejection are never retried. A non-fast-forward keeps its
  dedicated rebase-and-retry recovery. A **timed-out** push is transport-class
  (SA-0MY32RSBN009KAXA): it is killed and retried on this budget, and
  `PushTimeoutError` is raised only once the attempts are exhausted.
- **Observable:** every attempt logs `attempt N/3`, the delay and the same cwd;
  the attempt bound and backoff are module constants, and the sleep is the
  `_push_retry_sleep()` seam used by the hermetic tests. The trail is also
  carried in the push helper's `evidence_out` (`attempts` plus `retry_trail`
  entries of `{attempt, delay_seconds, reason}`), which `phase_finish` exposes
  on `report["steps"]["push"]` for both a successful and a gate-refused push —
  so a `--json` finish report shows the attempt trail, not just a log line
  (SA-0MVXEQEI500641SJ AC3). Auth/connect/5xx retries record `reason:
  "transport"` in the trail; a connection close records `"transport_close"`; a
  timed-out attempt records `"timeout"` (SA-0MY32RSBN009KAXA).

### Bounded leaf push loop, already-landed short-circuit and push outcomes
(SA-0MW22SEMV00230O5 AC2/AC3/AC4/AC5/AC6/AC7)

A plain leaf `finish` now absorbs the failures that used to strand items
under concurrent runs (a driven child was already retried on the infra budget
by `phase_drive`; the leaf was not):

- **Non-fast-forward is rebase-and-retried within the bounded budget.**
  `phase_finish` runs the push in a loop capped at `DEFAULT_INFRA_RETRY_LIMIT`
  rounds; each round fetches `origin/dev`, rebases the feature branch onto
  it and re-pushes from the worktree. A *second* concurrent advance (the
  observed repeated-race case) is recovered instead of failing the item. A
  rebase conflict is a genuine stop: `_recover_non_fast_forward_push` raises
  with an actionable message and never forces or silently mutates the worktree.
  Exhaustion records `reason: non_fast_forward` with `retries`/`budget` on the
  push step and posts a comment with the manual recovery commands.
- **The rebased hash propagates through repeated advances (SA-0MX3CWNY70067LC4,
  fix SA-0MX3CWJ90001KH2O).** A repeated concurrent `dev` advance during
  rebase-and-retry never aborts the loop as `subject_mismatch`: when a
  *recovery retry* push is itself rejected as non-fast-forward, the rebase has
  already rewritten the worktree's `HEAD`, so the stale pre-rebase hash would
  fail the next round's subject guard. Instead,
  `_recover_non_fast_forward_push` re-raises `PushNonFastForwardError` carrying
  the rebased HEAD in `rebased_commit`, and `phase_finish` advances its
  `commit_hash` to that hash (falling back to the worktree `HEAD`) before the
  next round's subject guard, push and report. `subject_mismatch` therefore
  remains reserved for a worktree that genuinely does not hold the pushed
  commit (missing, detached, or holding a different commit) — never for a
  legitimate rebase round. Regression tests:
  `test_recovery_rejection_carries_the_rebased_commit_on_the_raised_error` and
  `test_phase_finish_advances_commit_hash_from_a_recovery_rejection` in
  `skill/implement/tests/test_finish_push_robustness.py`.
- **Already-landed short-circuit (AC3/AC5).** Before the push, `finish` asks
  `_commit_is_on_origin_dev` — a **remote-verified** ancestry query that
  fetches `origin` first, never trusting a stale remote-tracking ref. When
  the commit is already an ancestor of `origin/dev` the push is treated as
  satisfied and **skipped** (`outcome: already_pushed`): re-running `finish`
  over a commit that an earlier run published converges straight to
  `in_review`, and a transport flake can never regress a landed item. The
  remote-verified result is also used as Step 6a's ancestry assertion (the
  fetch is not repeated).
- **No open regression by a transport failure (AC5).** A transport/connection
  failure re-checks remote ancestry before failing: if the commit landed
  concurrently it converges (`outcome: already_pushed`), and the outer
  failure handler reclassifies an already-landed commit as
  `push_landed_but_unverified` — never the misleading "push it manually".
- **Push outcomes (AC4).** Every `finish` push step and its work-item comment
  name the outcome: `pushed` (this run landed it), `already_pushed` (it was
  already on `origin/dev`), `push_failed` (nothing landed — the specific
  `reason` names why: `transport`, `timeout`, `non_fast_forward`, a
  `gate_reason=…` code, …), or `push_landed_but_unverified` (landed, but the
  post-push full-suite verdict could not be proven from the read-only cache,
  or the ancestry assertion failed).
- **At most one full-suite gate per finish (AC6).** Transport/fast-forward
  retries only re-run the **push**; the tree-keyed gate verdict is served from
  the cache, and the changed-scope gate (Step 3) is never re-entered by the
  retry loop. A non-fast-forward round rewrites the commit, so the retry's
  pushed tree is *new* — its verdict is served from the **change-set** key
  (`fingerprint_kind="change_set"`, the identical patch measured before the
  race; SA-0MWFJS9OL001ZTTC), so a rebase round costs seconds rather than a
  second ~5-18 min suite inside the lock. See
  [A lost push race does not re-run the full suite](#a-lost-push-race-does-not-re-run-the-full-suite-sa-0mwfjs9ol001zttc).
- **A retry push never gates an unbuilt tree (SA-0MWMRHW01009Q22Q).** The
  rebase that recovers a lost race pulls in `dev` commits whose source changes
  are absent from the gitignored build output (`packages/shared/dist`), so
  `_recover_non_fast_forward_push` **rebuilds** the rebased worktree (via the
  same `run_build` entry point as Step 2, with its build-originated churn
  excluded) **before** the retry push reaches the full-suite gate. A build
  failure fails **closed**: no push, an actionable comment naming the build
  failure and the worktree, and the item reset to `open`. A built-tree
  **freshness guard** generalises this to any tree-changing path before a push
  (amend, `git pull`, a rebase outside the recovery helper): the finish run
  records `HEAD^{tree}` after the build and rebuilds when it no longer matches,
  so the gate never measures the wrong tree. Costs one build per rebase round
  and **none** on the uncontended path. A gate failure whose symptom is a stale
  shared build (`TypeError: <export> is not a function`, a runtime error the
  load-flake retry deliberately does not match) is reported as a
  **build/resolution diagnosis** naming `packages/shared/dist` (push reason
  `stale_shared_build`), never as a failure of the pushed change set — and it
  still blocks, so a genuine red is never hidden. The same classification
  applies on a non-fast-forward **retry** push: the recovery rebase runs in the
  push loop's `try` body (not inside its `except` handler), so a gate refusal
  on the retried tree flows through the ordinary gate handler and keeps its
  real reason — a genuine red stays `test_failure`, a stale build stays
  `stale_shared_build` — instead of being misreported as another
  `non_fast_forward`.
- **Load-flake gate failures are labelled, not misread as code failures
  (AC7).** When a gate refusal's stderr names suite *load* errors (`Cannot
  find package …`, `Cannot find module …`, `MODULE_NOT_FOUND` — a missing
  shared build, an import failure), `phase_finish` retries the identical tree
  exactly once. When the retry passes, `report[steps][push][load_flake]`
  records `{failed_on_attempt, reason: "load_flake"}` and the log says
  *suite failed to load on attempt N, passed unmodified on attempt N+1* — so
  an environment flake under concurrent load reads as infrastructure, never
  as a regression. A reproducible load failure (both attempts fail) still
  blocks the push: the gate is never weakened.

### SSH keepalives and the transport-lost failure (SA-0MVWNHLQQ002TFZR)

Retrying alone does not fix a **deterministic** idle close. `.githooks/pre-push`
runs the full suite *after* git has opened the SSH connection and produces no
SSH traffic for the whole run (measured 11 min warm, 35 min cold), so a remote
that closes idle connections (GitHub does) drops the connection before the ref
update. Every attempt then fails the same way, burning a full suite run each
time, and the output reads as success ("full suite green") while `origin/dev`
never moves.

- **Keepalives travel with the code (AC1/AC2).** `git_push_to_dev()` sets
  `GIT_SSH_COMMAND` in its **push child environment** to an ssh invocation
  carrying `-o ServerAliveInterval=30 -o ServerAliveCountMax=20 -o
  TCPKeepAlive=yes` (`SSH_KEEPALIVE_OPTIONS`). Because it is applied by the
  push itself, a fresh clone or worktree gets it with no operator
  `~/.ssh/config` edit. The operator's own `GIT_SSH_COMMAND` is preserved: an
  existing `ssh ...` invocation has the options spliced after the `ssh` token,
  a command that already carries `ServerAliveInterval` is left untouched, and
  an unrecognised wrapper is kept (with a warning) rather than broken.
  (`ServerAliveInterval` is the effective option — the OS-level `TCPKeepAlive`
  alone defaults to ~2 h.)
- **A lost ref update is a distinct, loud failure (AC3).** When the bounded
  retries are exhausted on a transport close, `git_push_to_dev()` raises
  `PushTransportLostError` instead of returning a generic `False`. It records
  `evidence_out = {success: False, reason: "connection_closed",
  transport_lost: True, attempts, retry_trail, stderr_tail}` and `phase_finish`
  reports `report["steps"]["push"]["reason"] = "connection_closed"` with a
  comment that says *transport lost — not a test failure*. This distinguishes
  it from a red suite (`gate_reason=test_failure` / `reason: test_failure`),
  and `connection_closed` is on the infrastructure allow-list for the drive
  retry classifier, so a driven child is retried on the infra budget. The
  pre-push hook's green line is worded as a *gate* verdict ("test gate GREEN
  … the ref update follows") so it can never be misread as a landed push.
- **Regression coverage (AC4).** `skill/implement/tests/
  test_implement_push_transport_keepalive.py` simulates the closed connection
  (scripted `Popen` stderr) and asserts the keepalive child env, the distinct
  `PushTransportLostError`, `reason: connection_closed` rather than
  `test_failure`, and the infrastructure classification.

### Dev-push gate reason reporting (SA-0MVSJX5HS002DJHI AC2)

`.githooks/pre-push` prints a stable `gate_reason=<code>` line on failure,
derived from the runner's machine-readable aggregate via the shared
`skill/test/scripts/gate_reason.py` classifier, resolved repo-local first and
then from the installed global skill (`$HOME/.pi/agent/skills/test/scripts/`,
SA-0MVXEQE01008JW5R AC4) with a conservative `infrastructure` fallback when
no tier holds an importable copy. When the push fails,
`git_push_to_dev()` parses that line into
`evidence_out = {success: False, gate_reason, stderr_tail}` and
`phase_finish` raises `PushGateFailureError` carrying it. The finish report
then records `report["steps"]["push"]["reason"] = <code>` (for example
`slot_contention` or `test_failure`) and posts a work-item comment naming the
reason, the remedy and the gate output tail — instead of the generic
`reason: push_failed` / "git push to dev failed" that told an agent nothing
about fix-versus-retry. The reason vocabulary is the same one the
changed-scope gate reports (see
[gate failure diagnostics](#gate-failure-diagnostics-wl-0mvgut787000lndg));
the hook only consumes the runner's published notice codes, never re-defines
them.

#### Pushed-commit guard refusal (SA-0MW3H07A8004Q54C AC3)

§3a of `.githooks/pre-push` refuses a dev/main push **before** the suite runs
when the tree it would measure is not the pushed commit (or is dirty at it),
so it prints no `gate_reason=` line. `git_push_to_dev()` recognises the guard's
stable diagnostic instead and reports the distinct reason
`refused_by_pushed_commit_guard`, carrying the values the guard named:
`evidence_out["pushed_commit_guard"] = {pushed_sha, gate_head, gate_tree}`.
`phase_finish` records `report["steps"]["push"]["reason"] =
"refused_by_pushed_commit_guard"` plus
`report["steps"]["push"]["refused_by_pushed_commit_guard"]` with those three
values, and its remedy names the worktree push (`git push origin
HEAD:refs/heads/dev` from the worktree that holds the pushed commit). This is
the recovery the guard itself documents; finish's normal path already pushes
from that worktree, so the refusal is a fail-closed safety net, not a routine
outcome.

### Process-group kill (AC2)

`_kill_process_group(pid)` calls `os.killpg(os.getpgid(pid), signal.SIGKILL)`;
`ProcessLookupError` and `PermissionError` are silently swallowed (the process
may already have exited).  This is best-effort — the goal is to kill surviving
children, not to guarantee it.

### Recoverable state (AC3)

A push timeout never silently loses work:

1. The commit is already created locally before the push.
2. `PushTimeoutError` carries `commit_hash` and `branch`.
3. `wl_add_comment` posts a full manual-push instruction including both.
4. Status is reset to `open` (not abandoned).
5. The agent or operator can push manually with the posted instruction.

## Hook-free main-checkout hygiene (SA-0MX9FOYP2003I05Z)

`finish`'s main-checkout git hygiene steps must never block on a worklog
`post-checkout` / `post-merge` network sync. Incident SA-0MX90WZKU008BIRT:
`_fast_forward_local_dev_for_push` ran `git checkout dev` in the main
checkout; its `post-checkout` hook ran `wl sync`, which blocked in `git
fetch` for >9 minutes and tripped `run_cmd`'s 300 s timeout. `_sync_parent_branch`
(Step 8, `git merge --ff-only`) and the abort path's `_restore_repo_state`
(`git checkout` / `git pull`) carried the same exposure.

Contract:

- **Hooks disabled at the git level.** Every main-checkout hygiene git call
  (`_fast_forward_local_dev_for_push`'s `checkout` and both `merge --ff-only`
  steps, `_sync_parent_branch`'s `merge --ff-only`, and `_restore_repo_state`'s
  `checkout` / `pull`) is built with `_git_hooks_disabled_cmd(args)` —
  `git -c core.hooksPath=/dev/null <args>` — so a hook is impossible to run,
  even one that ignores any bypass variable.
- **Bypass environment too.** The same calls pass
  `env={**_HOOK_BYPASS_ENV}` (`WORKLOG_SKIP_POST_PULL=1`,
  `WORKLOG_SKIP_POST_CHECKOUT=1`), neutralising a hook reached from a
  non-`core.hooksPath` location.
- **The push is explicitly excluded.** `git_push_to_dev` is unchanged: its
  `pre-push` hook is the dev gate and must keep running.
- **Refusal contract unchanged.** A failing checkout still returns
  `checkout_failed`; a diverged fast-forward still returns `local_dev_diverged`
  with its own `own_churn` attribution.
- **Regression pin:** `skill/implement/tests/test_finish_git_step_hook_bypass.py`
  installs unconditional hanging hooks (marker file + `exec sleep`) and proves
  both steps finish well inside their budget, run no hook, and still
  fast-forward local `dev`.

### Timed-out hygiene step reaping (SA-0MX9FP00F005SB0F)

Every main-checkout hygiene git step in `_fast_forward_local_dev_for_push`,
`_sync_parent_branch` and `_restore_repo_state` runs through
`_run_hygiene_git_step` → `run_cmd(..., start_new_session=True,
reap_process_group_on_timeout=True)`. The step therefore owns its own process
group, and on `TimeoutExpired` the wrapper calls `_kill_process_group(proc.pid)`
plus `proc.wait()` and then waits (bounded, `_wait_for_process_group_exit`)
until the whole group is gone **before** raising `GitStepTimeoutError`: no
hook / `wl sync` child can survive reparented to PID 1 still holding
`.worklog/worklog-data.jsonl.lock` (incident SA-0MX90WZKU008BIRT).

The timeout is reported as a classified, actionable refusal:

- `_fast_forward_local_dev_for_push` returns `method="refused"`,
  `reason="git_step_timeout"` and a warning naming the command, timeout,
  commit and retained worktree (classified `infrastructure` in the
  finish-failure vocabulary).
- `_sync_parent_branch` returns `method="skipped"`,
  `reason="git_step_timeout"` with the same actionable warning (fail-open).
- `_restore_repo_state` logs the reaped timeout and continues.
- A `GitStepTimeoutError` escaping to `phase_finish` is a classified failure
  (`report["steps"]["finish"]["reason"] = "git_step_timeout"`, message naming
  the command, timeout, retained commit/branch/worktree) that still releases
  the claim (`open`, empty assignee) — never the generic
  `Unexpected error during finish` message.

- **Regression pin:** `skill/implement/tests/test_finish_git_step_timeout_reap.py`
  hangs a hygiene `git checkout` (git shim on PATH with a lock-holding child
  in the step's process group) and proves the timed-out step leaves no
  surviving process (none in the killed group), the store lock is released, a
  later worklog-style mutation lands, and the refusal is classified.

## Terminal-status read-back (no-op-push guarantee) (OSL-0MVME1PI5005WU58)

`implement.py finish` must never report success while the main-checkout store
holds a non-terminal state for the item. `phase_finish` writes the terminal
transition from `StatusLifecycle.__exit__`, which runs on **both** finish
paths — the push-with-diff path and the no-op-push path (a worktree branch
with no diff from `origin/dev`, e.g. a verification-only item whose evidence
is a worklog comment). The reproduction on OSL-0MVME1PI5005WU58 confirmed
that no step discards or overwrites that write, so the guarantee is enforced
rather than assumed. A **repeat finish** (re-running `finish` on an
already-pushed, clean worktree — the failed-push recovery path) converges
through this same no-op-push read-back; see the full-scope-fallback note
above]

After the `with` block (Step 8b), `phase_finish` calls
`_assert_terminal_status(work_item_id)`, which:

- reads the item back through `StatusLifecycle.show()` (the same
  prefix-to-sibling resolution as the write, so a cross-repo store — e.g. an
  `OSL-*` item from a SorraAgents worktree — is read from its own project
  store), and
- returns `{"success": True, "status": ..., "stage": ...}`, recorded as
  `report["steps"]["status_readback"]`, **or**
- raises `RuntimeError` when the store does not hold `status=completed` /
  `stage=in_review`.

The raised error flows through `phase_finish`'s normal `RuntimeError`
handler: the item is released to `open` and the run reports `success: false`
with the read-back message. That is the intended behaviour — a silently lost
or overwritten lifecycle write (the symptom recorded on OSL-0MVMB44C9008IXZX,
where finish reported success while the item stayed `open`) becomes a loud
failure instead of a green report.

Ordering guarantees:

- The read-back runs **only after** Step 6's confirmed successful push (it
  sits after the `with` block that contains the push), so a failed push, push
  timeout, or non-fast-forward failure still leaves the item `open` and never
  produces an `in_review` report.
- The read-back **reports**, it does not repair: it does not re-write the
  terminal status. Re-run `finish` (or complete the transition by hand) after
  investigating the store.
- Push-with-diff behaviour is unchanged — the assertion is additive and
  applies to both paths identically.

Regression pin: `skill/implement/tests/test_finish_no_diff_status.py` covers
the no-diff path (empty staged diff, no-op push success), the push-with-diff
companion, and the fail-loud path when the store is non-terminal.

### No-commit finalisation: refusal by default, `--verification-only` opt-in

`git_commit` used to return `True` both when it created a commit **and** when
the tree was clean, so `phase_finish` read the ambient `dev` HEAD (which can
be another item's published commit), pushed a no-op and wrote
`completed`/`in_review` for an item that produced no work. That is the silent
`in_review` lie this slice removes (SA-0MW74IJWI009NRZ1).

`git_commit` now returns a structured `CommitOutcome`
(`success`/`committed`/`hash`/`reason`); `bool(outcome)` keeps the historical
success/failure contract, so a caller that only tests truthiness is unchanged.
`phase_finish` branches on `committed` **and** on whether an existing commit is
attributable to the item (SA-0MW98UNVB0085LFA AC1):

| Commit outcome | Signal / attribution | Behaviour |
|---|---|---|
| a commit was created | — | Fast-forward, push, ancestry assertions, terminal write (unchanged) |
| clean tree, no new commit, an **attributable commit ahead of `origin/<parent_branch>`** | — | **Prior-run attribution**: the existing commit is named in the report, the completion comment and the retained-state interruption record, then fast-forwarded, pushed and finalised exactly like a fresh commit |
| clean tree, no commit | `--verification-only` **or** `verification_only` in the state file | Verification-only finalisation: no-op push, terminal write; report and completion comment say “no changes / no commit” and never name a hash |
| clean tree, no new commit, an **attributable commit already on `origin/<parent_branch>`** whose tree does not carry a red tree-keyed full-suite verdict | — | **Post-rebase convergence** (`already_pushed_rebase_recovery`, WL-0MXWTSNRC000TWB6 / SA-0MXT6B09B004PNSH): the published commit is named in the report and completion comment, the push step short-circuits `already_pushed` (no re-push) and the item is finalised. A green tree-keyed verdict converges silently; a **missing** verdict converges with a recorded notice; a **red** verdict still refuses `no_commit_no_signal` |
| clean tree, no commit, no attributable commit | neither | **Refused**: `success: false`, `steps.commit.reason = "no_commit_no_signal"`, no push, no terminal write, no completion comment; the item is released to `open` and the retained worktree is named with the exact opt-in |

**Refactor-reverted paths in the refusal (SA-0MXAHB7AE002Z12X).** When the
refactor step reverted or removed session-authored paths and the commit gate
would otherwise refuse `no_commit_no_signal`, the refusal message and the work
log comment name those paths (a `- Refactor step reverted/removed session
paths: <paths>` line) and `report["steps"]["commit"]` carries
`refactor_reverted_paths` — see the refactor-revert report section above.

**Interrupted-push re-run (SA-0MW98UNVB0085LFA).** A finish interrupted during
its push leaves a clean worktree whose commit already exists on the branch and
on local `dev` but not on `origin/dev`. Re-running `finish` creates no new
commit, so — instead of refusing — it attributes the **prior run's commit**:
the newest commit ahead of `origin/<parent_branch>` whose message references
the work-item id (`_commit_attribution`). The base is `origin/<parent_branch>`,
not local `dev`, because after an interrupted push the commit is already on
local `dev` and a local base would report “0 ahead”. Attribution stays strict:
a commit that does not mention the item is never claimed, so ambient HEAD from
another item is not attributed and a genuinely work-less worktree is still
refused (`no_commit_no_signal`). The refusal wording states that no commit is
attributable to the item — it never falsely claims “nothing was committed or
pushed”.

**Already-pushed re-run (WL-0MXWTSNRC000TWB6, SA-0MXT6B09B004PNSH).** When a
dev-push is rejected as non-fast-forward, `finish` rebases and retries; the
post-push verification is keyed on the pushed commit's tree, so a rebased tree
has no cached verdict and the run refuses `push_landed_but_unverified` while
the commit stays on `origin/dev`. Re-running `finish` converges instead of
refusing `no_commit_no_signal`: the commit is no longer *ahead* of
`origin/<parent_branch>`, so `_already_pushed_commit_convergence` finds the
newest commit reachable from `HEAD` whose message references the item,
remote-verifies it as an ancestor of `origin/<parent_branch>` and classifies
the **tree-keyed** full-suite cache evidence for its tree
(`_pushed_tree_verdict_state`: `green` / `missing` / `red`). The lookup is
over the worktree's branch history, so the attributable commit may be the tip
of `origin/<parent_branch>` **or an ancestor behind a tip that has since
advanced** — both converge as `already_pushed` naming the commit hash.

The rule is one consistent rule (also stated under *The commit already landed*
below): a **green** tree-keyed full-suite verdict converges silently; a
**missing** verdict converges with a recorded notice (the dev-push gate ran
when the commit landed; the audit re-verifies, F3); a **red** verdict for the
commit's exact tree still refuses `no_commit_no_signal` (no terminal write, no
re-push) so a known-red tree is never finalised. The load-bearing bounds are
fail-closed: the commit must be remote-verified as an ancestor of
`origin/<parent_branch>` **and** its message must reference this item, and the
verdict lookup is keyed on the commit's exact tree with
`fingerprint_kind="tree"` (a change-set mirror or another tree's entry never
counts). A worktree with no attributable commit anywhere is still refused.

Regression pin: `skill/implement/tests/test_finish_already_pushed_convergence.py`
covers the tip-of-origin case, the behind-the-tip case (dev advanced past the
item's published commit), missing-verdict convergence with its recorded
notice, the red-verdict refusal, the not-landed / foreign-item / other-tree
refusals and the work-less refusal.

`start <id> --verification-only` records the flag in
`.implement_state.json` (the single source of truth `drive` also reads);
`finish <id> --verification-only` supplies it directly. Either is sufficient,
and an item that genuinely needs no code change is still finalisable —
deliberately.

### Work-less classification (`drive` / `phase_parent`)

The refusal is also applied **before** `finish` runs. `_classify_child_worktree`
refines `_has_worktree_changes` into the question finish needs — `work`,
`verification-only`, `no-work` or `clean` — and a `no-work` child (state-file-only
dirty surface, or commits ahead not attributable to the item) is reported
`action: "not-finalisable"` in `children_processed` plus a structured
`not_finalisable_children` key. `finish` is never run for it, the child stays
open, and the parent is not advanced (SA-0MW74IKJE008JXDQ AC4). `finish`'s own
refusal is the defence in depth for a direct invocation.

Regression pin (same file): the default-refusal path (no terminal write, no
misattributed hash, item released to `open`) and the verification-only path
(terminal write persists, store read-back passes, report says no changes).

## Live-repo guard ownership and main-checkout coverage (WL-0MVPE2BY9001CR9O)

Two guards stand between a test run and a corrupted checkout, and they have
**one owner each** — no third implementation, and no divergence in what they
inspect:

| Guard | Owner | Entry point |
|---|---|---|
| **Outer** (release/implement path) | `guarded_run_all()` in `skill/test/scripts/run_tests.py` | the `run_tests.py` CLI and `implement.py`'s finish-gate test step both delegate to it |
| **Inner** (direct `pytest`) | `LiveRepoMutationGuard` registered by `skill/shared/live_repo_guard.py:register` | the repo-root `conftest.py` (and any fixture that arms it for a `tmp_path` repo) |

`guarded_run_all` also owns the `LIVE_REPO_GUARD_ACTIVE` recursion marker: when
it is set by an outer guard the call stands down, and while it holds the marker
the inner plugin stands down. Exactly one guard owns a run — never both, never
neither. Both implementations take their snapshot/diff surface from the shared
`git_sandbox` helpers (`snapshot_guarded_roots`, `diff_guarded_roots`,
`describe_guarded_diff`), which is what keeps the two nets identical.

### What each guard watches

The surface is refs + local config + working tree of **every checkout the run
can reach**:

- the guarded root (the checkout the run was started in), and
- **its main checkout**, whenever the guarded root is a linked worktree
  (`<main>/.worklog/worktrees/<wl-…>`), resolved from git plumbing
  (`git rev-parse --git-common-dir`) — never from a directory-name pattern.

Both checkouts are needed because a worktree-scoped run shares one object store
*and* a symlinked `node_modules` chain
(`<worktree>/node_modules -> <main>/node_modules`, with
`node_modules/@worklog/shared -> ../../packages/shared`) with the main checkout.
A root-only snapshot pair therefore reported the 2026-10-26 `packages/shared`
wipe — a worktree-scoped `finish` that unlinked 25 tracked files in the main
checkout — as a fully clean run (see
[rca-main-checkout-wipe.md](rca-main-checkout-wipe.md)).

The exclusions that keep the guard free of false positives are applied **per
checkout**, so the main checkout's own churn is never a failure:

- refs checked out in a registered worktree other than *that* checkout's root,
  plus the `branch.<name>.*` config those worktrees own (ownership-based,
  SA-0MV8311B3005DNG8) — so `implement.py finish`'s own **post-push** fast-forward in
  the main checkout, and worktrees registered/removed mid-run, are churn;
- `refs/heads/dev` and the whole `refs/remotes/origin/*` namespace
  (WL-0MV5MYBKJ0033P8U);
- `refs/worklog/*` (worklog tooling refs).

Working-tree churn is attributed rather than excluded wholesale
(SA-0MUIJAHXS003M7BG), and the attribution is **role-scoped** by root
(WL-0MWR1OXHX001KJC6) in the shared `diff_guarded_roots`: a path that was
**already dirty at run start** and is clean at run end was resolved during the
run (a sibling session committing work it had itself dirtied in the shared
checkout), so it does not fail the run on **either** root. A path in the
**guarded root** that becomes dirty from a clean start is still a mutation
(delete/modify/create), and so is a path that stays dirty with a different
status code. The shared **main checkout** narrows that direction to the damage
class a suite can plausibly cause — a **tracked-file deletion** (`D` in either
column, the 2026-10-26 `packages/shared` wipe class): a newly dirty ` M`,
`M `, `MM`, `??` or staged-addition path there is excluded as
concurrent-session churn. Refs and config stay fully verdict-bearing on both
roots. The excluded entries are never silent: the run result carries the note
(`excluded: concurrently resolved working-tree change in <checkout>: <path>
[<code>]`), both buckets are named in the result's `excluded.status`
(`removed` for resolved pre-existing dirt, `narrowed` for the main checkout's
non-deletion shapes), and `implement.py finish`'s test gate logs it
(`Live-repo guard note: …`) plus records it in the JSON report under
`live_repo_excluded`. Full rule, the excluded-bucket JSON contract and the
pinned blind spots: §8.5 of [test-isolation.md](test-isolation.md).

**What a finish-time excluded note means.** A `live_repo_excluded` note on a
finish report is the gate's record of churn it **attributed away**: foreign
working-tree movement in the main checkout (or a resolved pre-dirty path) that
did **not** fail the run and did **not** block the push. It is informational —
the gate's verdict is derived from the plumbing rule above, never from the note
— and it names the checkout, path and status code plus the likely owner
(`[likely actor: …]`, or the explicit `unknown` fallback described under
*Concurrent-actor evidence*). A genuine mutation is **not** reported as a note:
`live_repo_mutation` still fails the finish gate and is still classified
`GATE_FAILURE_INFRASTRUCTURE` (`kind: infrastructure`), naming every mutated
checkout and path, so a red gate can never be mistaken for excluded churn.

A **failure names the mutated checkout and every mutated path in it**, e.g.:

```
live-repo mutation detected: the test suite changed a guarded checkout for
…/.worklog/worktrees/wl-… . The run is failed so a corrupted checkout cannot be pushed as green.
  in main checkout /home/…/ContextHub:
  added path     [ D] packages/shared/src/database.ts
```

### Cost

The extra surface is **git plumbing only**: one extra read-only snapshot per
run (`git for-each-ref`, `git config --local --list`,
`git worktree list --porcelain`, and one `git status`) plus the same again at
the end. Nothing is added per test: the per-test guard still compares the cheap
refs+config fingerprint first and only pays for the full working-tree snapshot
when that fingerprint actually moved (F5 AC4). The fingerprint is a *trigger*,
never a verdict — the authoritative diff decides, so excluded-set churn can
never fail a clean run (SA-0MUINEW6X0034C65).

Regression pins: `skill/shared/tests/test_git_sandbox.py` (`TestGuardedRoots`,
`TestWorkingTreeAttribution`, `TestWorkingTreeAttributionIncidents`,
`TestWorkingTreeAttributionBoundaries`),
`skill/test/tests/test_guarded_run_all.py`
(`test_guarded_run_from_worktree_fails_on_main_checkout_deletion`,
`test_guarded_run_fast_forward_of_main_checkout_dev_is_expected_churn`,
`test_guarded_run_reports_excluded_churn_without_failing`,
`test_guarded_run_still_fails_on_a_newly_dirty_tracked_path`) and
`tests/test_live_repo_mutation_guard.py`
(`TestConftestGuardCoversMainCheckout`, `TestWorkingTreeAttributionNested`).

## Finish main-checkout guard (WL-0MVPADZ1Z000FOSG AC3)

The test guards above protect a **test run**. But `implement.py finish`
itself operates on the main checkout — post-push fast-forward, Step-6b worktree
removal and the post-push ancestry assertion (the Step-6 dev push now runs from
the worktree that holds the pushed commit, SA-0MVTFMB7K002Y1F3) — so a foreign
actor mutating the main checkout mid-finish (the 2026-10-26 `packages/shared`
wipe) could still be silently carried into the main checkout's bookkeeping or
a subsequent `git commit -a`. The finish main-checkout guard closes that
window on the success path **and** on every pre-push abort path
(SA-0MVXVBYXI000QMXM):

- **Snapshot at run start** (`_snapshot_main_checkout`): the main
  checkout's working-tree status surface (`git status --porcelain=v1`,
  `{path: code}`, `.worklog/` filtered out) is captured right after the
  placement gate — before build/test/commit.
- **Verify on every pre-push abort**: build failure, gate failure (JSON mode
  and retries exhausted) and the interactive user abort each record a verify
  before `finish` returns, so `verifies` is **never empty** on a failure
  report produced by those paths (the 2026-10-31 shape — `verifies: []` on a
  gate abort while 37 foreign deletions sat in the main checkout — can no
  longer happen). The refactor check records an **advisory** verify (see
  below).
- **Scope of the guarantee**: the guard's verify points are the stages in its
  table. Two refusals are raised *before* either verify point — the build-churn
  exclusion refusal (Step 2b) and the stale shared-package resolution refusal
  (Step 2c) — and return with their own loud messages without recording a
  verify. They are worktree-local refusals outside the guard's failure-path
  set; an operator reading a report from one of them sees the refusal message
  itself, never `verifies`.
- **Verify before the push** (Step 5b, `pre_push`): the local-`dev`
  fast-forward is **deferred until after the push reports success**
  (WL-0MWFKDH78002T2CR AC1), so the pre-push verify expects a checkout
  finish itself has not yet touched: `own_churn` is empty here and anything
  that changed since the baseline aborts.
- **Verify before worktree removal** (Step 6c, `pre_worktree_removal`): a
  mutation that appeared while the push ran (e.g. a concurrent actor) must
  still abort loudly.

### Step 0.5: the placement gate scans the main checkout from inside the worktree

Before the build, `phase_finish` runs the placement gate
(`_worktree_placement_violation`). It scans the **main checkout** from
*inside the worktree*: `cwd` never short-circuits the scan, so a child that
writes through an absolute path under the main checkout is caught even while
its `cwd` is the worktree. The tightened rule (parent SA-0MWRCSJK8000H9HA) is
that non-excluded main-checkout dirt is a placement violation **even when the
worktree also holds work** — dirty files *or* commits ahead. The worktree's
own state only selects the message. Pre-existing ambient dirt is exempted at
the single baseline seam `_attributable_foreign_paths`, fed by
`read_session_baseline(worktree_path, work_item_id)`; without a baseline every
non-excluded path fails closed. A violation records
`report["steps"]["worktree_placement"]` with `success: False` and
`reason: "placement_violation"`, and leaves the item `open`. The preserved exemptions,
the cwd/sibling asymmetry and the recovery are enumerated in
[worktree isolation](worktree-isolation.md#the-placement-guard).

### Verify stages

Every verify calls `_verify_main_checkout`, which appends
`{stage, at, verdict, offending?, actor_evidence?}` to `guard["verifies"]`
and updates `guard["verdict"]`. `VERIFY_STAGES` (in
`skill/implement/scripts/implement.py`) is the complete vocabulary; a
docs-consistency test (`skill/implement/tests/test_guard_docs.py`) fails when
this table and the constant drift apart.

| Stage | When it runs | Aborts the run? |
|---|---|---|
| `refactor` | the Step-1 refactor check reports issues | **no** — advisory: report entry plus a wl comment, then finish continues |
| `build_failure` | the Step-2 build fails | yes (the run is already failing) |
| `gate_failure` | the Step-3 gate fails in `--json` mode, or every fix-and-re-run retry is exhausted | yes (already failing) |
| `user_abort` | the interactive fix loop's `abort` choice (or EOF/`KeyboardInterrupt`) | yes (already failing) |
| `pre_push` | before the push (the local-`dev` fast-forward is deferred until after push success, so there is no own churn yet) | yes — `_abort_on_main_checkout_violation` |
| `pre_worktree_removal` | after the push and the post-push local-`dev` fast-forward (its churn is attributed via `own_churn`), before the worktree is removed | yes — `_abort_on_main_checkout_violation` |

A verify that passes still records a `pass` entry, so a green main checkout is
observable on every path (e.g.
`test_finish_main_checkout_guard.py::test_clean_gate_abort_records_passing_failure_verify`).
The failure paths record their verify **after** the path's own failure action:
a build failure has already posted its build-failure comment, the
test-retries-exhausted path its gate-failure comment, the user abort its abort
comment; the
JSON-mode gate failure posts no failure comment (the report carries
`message`/`test_phase` instead) and the interactive `input()` prompt never runs
in that mode.

### Loud-comment contract (both comments, never one instead of the other)

On a violation the guard posts the same message via `wl_add_comment` on every
stage, aborting or advisory:

- **Two comments, in order, on the failure paths.** The path's pre-existing
  failure comment is posted first, then the guard's main-checkout comment — a
  guard comment never *replaces* the failure explanation (fail loud, never
  silent).
- **Advisory refactor comment.** The refactor verify is evaluated for its own
  sake — `run_refactor` failure is a non-gating warning today — so its comment
  is prefixed `Advisory only — this guard verify does not abort the run
  (refactor step):`. Treating it as an abort source would create a new
  false-positive class from a pre-existing advisory step
  (SA-0MUIJAHXS003M7BG).
- **Aborting stages raise after commenting.** `_abort_on_main_checkout_violation`
  (push-path stages) and `_record_main_checkout_verify(..., aborting=True)`
  (failure-path stages) post the comment and then abort; `phase_finish` raises
  inside the `StatusLifecycle` context, so the work item stays `open` (never
  `completed`/`in_review`) and the audit trail survives the status reset.
- **Message content.** The abort message names the stage, **every** offending
  path (`<path> [<code>]`, capped at 20 lines plus `… and N more`), the
  concurrent-actor evidence available at runtime (the main checkout's and
  sibling worktrees' `.implement_state.json` entries, one bounded `wl` claim
  lookup, the main-checkout lock holder, live processes whose cwd is the main
  checkout, or `unknown`) and the **cross-item** recovery clause
  (`_cross_item_recovery_clause`): the changes belong to another session, and
  the reader must never restore, stash or discard them, must identify the
  owning pane/work item (searching
  `.worklog/worktrees/*/.implement_state.json` and
  `wl list --status in-progress` when attribution is `unknown`), let that
  session commit or finish, then re-run `implement.py finish`. The evidence
  comes from the read-only shared helper `skill/shared/concurrent_actor.py`
  (see *Concurrent-actor evidence* below).

  The old advice to run `git checkout -- <path>` / `git restore <path>` was
  **removed**: for a cross-item refusal that dirt is another session's
  uncommitted work, so restoring it is destructive
  (SA-0MX0G2RAY00993FW). Recovery for a *pure* build-artefact mutation (no
  owning session) is documented in
  [worktree-isolation.md](worktree-isolation.md#cross-item-recovery).

Pre-existing dirty files present in the baseline snapshot and project-declared
expected-dirty paths are never a failure.

### Report fields

| Field | Meaning |
|---|---|
| `guard["repo_root"]` | The main checkout the guard snapshots and verifies (`_resolve_main_repo_root`, below) |
| `guard["snapshot_at"]` | ISO timestamp of the baseline snapshot |
| `guard["baseline_paths"]` | Number of dirty/untracked entries in the baseline snapshot |
| `guard["own_churn"]` | The attribution allow-list: checkout-relative paths from finish's **post-push** fast-forward that were observed dirty in this checkout (never a deletion). Empty for every pre-push verify — the advance is deferred until after the push succeeds (WL-0MWFKDH78002T2CR AC1) |
| `guard["verifies"]` | Ordered list of verify entries, one per verify point reached |
| `guard["verdict"]` | Verdict of the most recent verify (`pass` or `fail`) |
| `verifies[].stage` | The stage label from the table above (`VERIFY_STAGES`) |
| `verifies[].at` | ISO timestamp of that verify |
| `verifies[].verdict` | `pass` or `fail` |
| `verifies[].offending` | One `"<path> [<code>]"` entry per offending path — present only on `fail` |
| `verifies[].actor_evidence` | Concurrent-actor evidence string, or `unknown` — present only on `fail` |

### Attribution contract (`own_churn`)

`own_churn` is the only thing the guard allow-lists beyond `.worklog/` and
project expected-dirty paths, so it may name **nothing this run did not do in
this checkout** (SA-0MVXVC03O0034A7V). `_record_finish_own_churn` constrains it
three ways and `_main_checkout_guard_violations` enforces the rest:

- **The finished repo only.** `repo_root` must be the root of the finished
  working tree *and* its main checkout. `_repository_root_mismatch` refuses a
  subdirectory, a linked worktree or a sibling checkout loudly
  (`git rev-parse --show-toplevel` must be `repo_root` itself; the parent of
  `git rev-parse --git-common-dir` must be `repo_root`), and a refusal
  allow-lists nothing.
- **Observed churn only.** Every `git diff --name-only` path must be
  checkout-relative (absolute and `..`-escaping spellings are dropped), must
  resolve inside `repo_root`, and must have been **observed dirty in this
  checkout** after the advance (the post-fast-forward status map). Dropped
  paths are reported as a diagnostic in
  `report["steps"]["local_dev_fast_forward"]` (`not_observed`) and are never
  allow-listed — the 2026-10-31 cross-checkout attribution incident was a
  finish reporting seven paths that were merely *in the commit* local `dev`
  advanced to.
- **Deletions are never allow-listed.** A `D` entry is foreign by
  construction (a fast-forward cannot delete a file relative to the tracked
  tree), even when the path also appears in `own_churn`. A foreign spelling
  of a dirty path simply does not compare equal to the normalised
  checkout-relative status path, so the real path stays offending.

Proven by `skill/implement/tests/test_finish_cross_checkout_attribution.py`
(`test_own_churn_excludes_paths_not_observed_dirty`,
`test_own_churn_refuses_a_root_that_is_not_the_repository`,
`test_guard_never_allow_lists_a_foreign_spelling_of_a_dirty_path`,
`test_guard_still_never_allow_lists_a_deletion`,
`test_finish_never_acts_on_a_sibling_checkout`) and
`skill/implement/tests/test_finish_main_checkout_guard.py`
(`test_violations_own_churn_allow_list_never_hides_deletion`,
`test_violations_own_churn_list_only_matches_listed_paths`).

### Concurrent-actor evidence (second signal)

When the guard records a failure it appends a **concurrent-actor evidence**
string to the failure note (`verifies[].actor_evidence`, and the abort message's
`Concurrent actor evidence:` line), and each excluded-churn note carries the
same signal (`[likely actor: …]`) wherever it is rendered: `run_tests.py`'s text
output and `live_repo_excluded` JSON notes, the inner plugin's session output,
and `finish`'s report (`report["live_repo_excluded"]` /
`report["live_repo_actor_evidence"]`). `finish` adopts a note the guard already
annotated instead of looking the evidence up a second time
(WL-0MWR1P1F3008AH3V). The evidence is produced by the read-only shared helper
`skill/shared/concurrent_actor.py` (`describe_concurrent_actor`,
`annotate_excluded_notes`), so the outer guard, the inner plugin and the finish
report share one contract instead of duplicating a probe.

Sources, in priority order, each optional:

1. **`.implement_state.json`** — the main checkout's own state file and its
   registered sibling worktrees' state files
   (`<main>/.worklog/worktrees/*/.implement_state.json`). A state file is a
   candidate only when its `repo_root` resolves to this main checkout and its
   `worktree_path` lives inside it; this run's own worktree and item are
   excluded so a finish never names itself.
2. **Claimed items** — one **bounded** `wl list --status in-progress` lookup
   (`DEFAULT_WL_LOOKUP_TIMEOUT_SECONDS`, `DEFAULT_WL_LOOKUP_LIMIT`), filtered
   to items with a non-empty assignee. The lookup is skipped entirely when the
   repository has no initialised `.worklog` store, so a hermetic fixture never
   resolves an unrelated ambient store.
3. **Main-checkout lock holder** — `RepoLock.read_holder()` /
   `describe_holder()` metadata, consulted only when the holder records a live
   pid and a work item that is not this run's own (finish holds this lock).
4. **Live processes** — pids whose `/proc/<pid>/cwd` resolves to the main
   checkout (Linux only, bounded). These name a session rather than a work item
   and are appended beside a named owner. A process that also carries
   `IMPLEMENT_WORKTREE_PATH` in its `/proc/<pid>/environ` correlates with the
   candidate that owns that worktree, so a driven child that strayed into the
   shared checkout is attributed to its item.

**Informational only.** The verdict is derived solely from the git-plumbing
rule above; actor evidence never turns a green run red or a red run green and
never excuses a tracked-file deletion. It is a **documented second signal**,
never a substitute for the plumbing rule and never a path-name or `wl-*`
heuristic. Every error degrades to `unknown` and is never raised into the
verdict path. The helper runs at most once per guarded run, when a guard builds
a note or failure message (never in the per-test fingerprint path); it adds no
subprocess to the per-test guard path.
Pinned by
`skill/shared/tests/test_concurrent_actor.py` and
`skill/implement/tests/test_finish_main_checkout_guard.py` (the finish-side
delegation and note annotation).

#### Correlation contract (multi-candidate ranking)

Several parallel driven sessions are the normal mode, so "more than one
candidate owner" cannot by itself mean `unknown` (SA-0MX0G2M2J006XYQV). When
the caller supplies the guard's `offending_paths`, a source that yields several
candidates is **ranked** instead of declined:

| Signal | Evidence | Score |
|---|---|---|
| Key-Files overlap | The offending paths overlap the Key Files of the candidate's claimed item (`wl show <id> --json`, parsed by the same `shared.key_files` parser the dirty-tree classifier uses) | number of overlapping paths |
| pid evidence | A live process whose cwd is the main checkout carries the candidate's worktree in `IMPLEMENT_WORKTREE_PATH` | 1 |

- **One winner only.** The single best score is named, and the evidence text
  carries the correlation signal (e.g. `work item WL-B (…); key-file overlap:
  packages/shared/src.ts` or `…; pid 1234 with cwd in the main checkout`).
- **Decline on anything inconclusive.** A tie between the top scorers, a best
  score of zero, or contradictory signals (one candidate matches by pid,
  another by Key Files) still returns `unknown` — never a confidently wrong
  name.
- **Bounded and read-only.** At most `DEFAULT_WL_LOOKUP_LIMIT` `wl show`
  lookups are spent, each bounded by `DEFAULT_WL_LOOKUP_TIMEOUT_SECONDS`; the
  helper still writes nothing. A missing store/parser, a timeout or a malformed
  payload simply removes the Key-Files signal, which can only make the result
  more conservative.
- **No fall-through.** A source that stays inconclusive returns `unknown`
  rather than consulting a lower-priority source.
- **Opt-in.** Callers that pass no `offending_paths` keep the previous
  decline-on-ambiguity behaviour unchanged; attribution remains informational
  and the guard verdict is identical whether an owner is named or not.

### Fail-closed `repo_root` resolution

`_resolve_main_repo_root` **derives** the main checkout instead of trusting
`state.repo_root`. The stored value is accepted only when it resolves to the
same main checkout `_get_repo_root` derives from the worktree; a stale value
(the worktree itself or a path inside it — MS-0MVM7NJF70037YU4) or a value
naming a sibling checkout is **rejected, logged and replaced by the derived
root**, because a trusted foreign root made `finish` snapshot, fast-forward
and push another repository. When derivation is impossible the documented
fallback (stated root, else discovery from the current directory) is logged
too, so a silently trusted value cannot exist. The removal safety gates stay
untouched — the fix supplies the correct root rather than relaxing a check.
Pinned by `skill/implement/tests/test_repo_root_resolution.py`
(`test_resolve_main_repo_root_rejects_stated_sibling_checkout`,
`test_finish_rejects_stale_state_repo_root_and_removes_worktree`,
`test_resolve_main_repo_root_falls_back_loudly_when_underivable`,
`test_remove_worktree_still_refuses_the_main_checkout`).

Regression pins overall: `skill/implement/tests/test_finish_main_checkout_guard.py`
(failure-path verifies, the loud-abort message, clean-run behaviour) and the
existing `skill/implement/tests/test_finish_no_diff_status.py` (must stay
green — a clean finish is unaffected).

## Write-surface confinement audit (SA-0MVXVC0KB004XDH0)

The guard and the cleanup path are safety mechanisms, so their *own* write
surfaces were audited: every write must land inside `repo_root`, inside the own
worktree, or in the worklog store — never in another checkout and never in an
unrelated directory. The table is the contract; every row is pinned by a test
that asserts observable behaviour (no source greps).

| Surface | Writes | Resolved root | Confinement | Evidence |
|---|---|---|---|---|
| `_snapshot_main_checkout` / `_main_checkout_status_map` | nothing — `git status --porcelain=v1` read only | `repo_root` | confined (read-only) | `test_finish_write_surface_confinement.py::test_guard_surfaces_leave_the_checkout_byte_identical` |
| `_verify_main_checkout` / `_main_checkout_guard_violations` | nothing — re-snapshot plus an in-memory verdict | `repo_root` | confined (read-only; never restores a foreign deletion) | `test_finish_write_surface_confinement.py::test_guard_verify_reports_a_foreign_deletion_without_touching_it` |
| `_main_checkout_actor_evidence` / `describe_concurrent_actor` | nothing — `.implement_state.json` reads, the lock file's diagnostic metadata, bounded `wl list`/`wl show` lookups and `/proc/<pid>/{cwd,environ}` reads | `repo_root` | confined (read-only; the `wl` store is only queried when initialised) | `test_finish_write_surface_confinement.py::test_guard_surfaces_leave_the_checkout_byte_identical`, `skill/shared/tests/test_concurrent_actor.py::test_helper_is_read_only`, `skill/shared/tests/test_concurrent_actor.py::test_helper_is_read_only_across_several_candidates` |
| `_fast_forward_local_dev_for_push` | `git fetch` / `checkout` / `merge --ff-only` — refs and working tree | `repo_root` | confined — every git call uses `cwd=repo_root` | `test_finish_write_surface_confinement.py::test_main_checkout_git_operations_only_run_in_repo_root` |
| `_restore_local_dev_after_failed_push` | `git reset --merge` / `git update-ref` | `repo_root` | confined — same `cwd` rule | `test_finish_write_surface_confinement.py::test_main_checkout_git_operations_only_run_in_repo_root` |
| `_sync_parent_branch` | `git fetch` / `merge --ff-only` on the shared branch | `repo_root` | confined — same `cwd` rule | `test_finish_write_surface_confinement.py::test_main_checkout_git_operations_only_run_in_repo_root` |
| `git_push_to_dev` | remote refs plus the checkout's remote-tracking refs | the checkout holding the pushed commit (the worktree) | confined | `skill/implement/tests/test_implement_push_from_worktree.py` |
| `cleanup_worktree_processes` / `wl cleanup-worktree` | signals only PIDs the CLI registered under the exact path; no filesystem writes; spawned with `cwd` outside the target and in its own session | the named worktree | confined to the named worktree, invoker excluded | `tests/test_implement_cleanup_worktree_self_exclusion.py` |
| `write_state` / `remove_state` | `<worktree>/.implement_state.json` | the own worktree | confined | `test_finish_write_surface_confinement.py::test_state_file_surface_stays_inside_the_worktree` |
| `_remove_worktree` | `git worktree remove` plus a manual `shutil.rmtree` fallback | `repo_root` / the named worktree | **not confined — fixed here**: the fallback ran unconditionally and deleted any directory outside the repo that lacked `.git/`; a new gate refuses every target git does not register as a worktree of `repo_root` (and fails closed when the registry is unreadable) | `test_finish_write_surface_confinement.py::test_remove_worktree_refuses_a_directory_outside_the_repository`, `test_finish_write_surface_confinement.py::test_remove_worktree_refuses_when_ownership_cannot_be_proven`, `test_finish_write_surface_confinement.py::test_remove_worktree_removes_only_the_registered_worktree` |
| `acquire_main_checkout_lock` | `<repo_root>/.worklog/locks/main-checkout.lock` | `repo_root` | confined | `skill/implement/tests/test_finish_main_checkout_lock.py` |
| `phase_finish` per-child lock (`_new_child_lock` / `WorkItemLock`) | `<worklog>/locks/child-<id>.lock` — owner metadata written through the locked descriptor | the worklog store | confined — never inside a worktree; test-isolated through `IMPLEMENT_CHILD_LOCK_DIR` | `skill/implement/tests/test_finish_child_lock.py` |
| `would_be_commit_index` / `_remove_gate_index` | a temporary index inside the checkout's git directory | `repo_root/.git` | confined | `skill/implement/tests/test_finish_gate_temp_index.py` |
| `wl_add_comment` (the guard's fail-loud comment) | the worklog store, through the `wl` CLI | n/a (store, not a checkout) | confined — no checkout file is touched | `test_finish_write_surface_confinement.py::test_wl_add_comment_writes_the_worklog_store_not_the_checkout` |
| `StatusLifecycle` / `_safety_reset_if_in_progress` | the worklog store | n/a (store, not a checkout) | confined — no checkout file is touched | `tests/test_assignee_release_all_skills.py` |

Two consequences of the audit are worth naming:

- **A removal refusal never fails a finish or an abort.** A confinement refusal
  retains the tree and is reported (`report["steps"]["worktree_removal"]
  ["refused"]`, `report["worktree_refused"]` on abort) instead of turning an
  already-pushed finish into a failure.
- **Read-only means read-only.** The guard reports a foreign mutation and
  aborts; it never restores, reverts or "fixes" the offending path — the
  recovery command belongs to the operator.

Cross-repo *locking* is out of scope here (WL-0MVPE2DA7007WF84 /
WL-0MVWK20DK004TQZM); this section audits confinement only.

## Driven-child confinement enforcement (`IMPLEMENT_WORKTREE_PATH`) (SA-0MX0G26S4001V4VR)

`phase_drive` exports `IMPLEMENT_WORKTREE_PATH` into every driven child "so
the child can verify its worktree root before its first edit", but before this
item **no code path read it**: confinement was a documented convention, and
`phase_start` deliberately skips its pre-claim main-checkout check when invoked
from inside a linked worktree (correct for a resuming child). A driven child
that `cd`-ed to the shared checkout therefore got no pre-check at all — the
only backstop was the driver's after-the-fact placement scan, which runs once
the session has ended and the shared checkout is already dirty for every other
session.

### The chokepoint

`_main` calls `_enforce_driven_confinement()` immediately after argument
parsing and **before any phase runs** — hence before the first mutation — so
every subcommand (`start`, `finish`, `abort`, `parent`, `drive`, `cleanup`) is
covered by one guard, not six. A refusal is JSON when `--json` is passed
(`{phase, work_item_id, success: false, confinement, message}`) and a logged
error otherwise, and it returns non-zero without claiming an assignee, writing
a worktree or commenting on the item.

One path-classification rule (`_confinement_verdict`): a path is allowed when
**either**

1. the git working-tree root containing it (`git rev-parse --show-toplevel`
   through `_checkout_root_for`) is exactly the declared worktree — that single
   comparison covers the main checkout, a sibling item's linked worktree and an
   unrelated repository — **or**
2. the path lies under `<declared>/<submodule-path>` for a submodule declared
   in the **declared worktree's** `.gitmodules`
   (`iter_declared_submodule_paths` + `enclosing_submodule_path` from
   `shared.worktree_deps`) **and** that inner root is a real submodule checkout:
   its git dir resolves inside the worktree's git dir
   (`_is_worktree_submodule_checkout`). The worktree's own `.gitmodules` is
   read (a worktree carries its own checked-out copy), so a branch that
   introduces a submodule is honoured; the allowance fails closed — an
   undeclared nested checkout, a missing/unreadable `.gitmodules` and an inner
   git dir outside the worktree's git dir all refuse.

There is no second classification scheme: the submodule allowance extends the
same verdict, and it is the only place a nested checkout is accepted. A refusal
classifies `is_main_checkout` by comparing against the **true main checkout
root** (`_get_repo_root(declared)` via `--git-common-dir`), never the nearest
toplevel, so a nested submodule is never mislabelled "the main checkout".

### The declaration (`_declared_worktree`)

The variable is read in exactly one place. Absence is the non-driven case
(pass-through: today's behaviour), and every unusable value fails **closed**
with an actionable message instead of silently disabling the guard:

| Value | Verdict |
|---|---|
| unset | allowed — "not a driven session", the policy does not apply |
| empty / whitespace | refused — must be the absolute worktree path |
| relative | refused — ambiguous, it would resolve against whatever `cwd` |
| missing directory | refused — the worktree must exist first |
| existing dir with no `.git` pointer file | refused — not a linked worktree (never the main checkout, never an arbitrary dir) |
| absolute linked worktree | the declared root |

### `confinement-check` (machine-readable policy query)

```bash
python3 skill/implement/scripts/implement.py confinement-check [--path <target>]
```

Always prints JSON `{allowed, worktree, code_root, cwd, checkout_root, repo_root, submodule_path, reason}`
(`code_root` echoes `IMPLEMENT_CODE_ROOT`, or `null` when unset; `repo_root` is
the true main checkout root derived from the declared worktree; `submodule_path`
is the enclosing declared submodule path, or `null` when none matched) and
exits `1` when the resolved path is outside the declared worktree. It is
exempt from the chokepoint (it *is* the policy query, so it must be able to
report a refusal) and is the entry point a follow-on pre-edit extension calls
to judge a write target **before** the write: a not-yet-created path resolves
through its nearest existing ancestor.

### Pre-edit confinement extension (SA-0MX0G2AL0007WKPX)

The chokepoint above refuses a driven child at its next `implement.py` call,
but a stray `write`/`edit` tool call never passes through `implement.py`. A
bundled Pi extension closes that window: `phase_drive`'s spawners pass an
explicit `-e <extension>` to every child, and Pi honours `-e` even together
with `--no-extensions` (which disables extension *discovery* only — the
`DefaultResourceLoader` keeps CLI-enabled extension paths).

| File | Role |
|---|---|
| `skill/implement/extensions/worktree_confinement.ts` | Pi entry point: one `tool_call` handler, `isToolCallEventType` for `write`/`edit`, delegating to the JS module |
| `skill/implement/extensions/worktree_confinement.js` | The judgement, with no Pi imports (same split as `pi-client/proxy-sse-signals`), so plain Node can drive it |
| `skill/implement/extensions/tests/confinement_harness.mjs` | Node driver: one scenario per invocation, one JSON line out |

**No second path policy.** The module normalises the tool's `path` the way the
built-in tools resolve it (relative to the session cwd, plus `~`, `@` mention
and `file://` forms) and asks `implement.py confinement-check --path
<target>`; the exit code decides. The normalisation matters for confinement:
resolving `~/x` as `<cwd>/~/x` would let an out-of-worktree write pass.

**Fail modes.** `IMPLEMENT_WORKTREE_PATH` unset is a no-op (the checker is
never spawned); allowed → no block; refused (main checkout, sibling worktree,
unrelated repository, outside any git work tree) → block naming both the
declared worktree and the refused path; set-but-unusable or an unrunnable
checker → **block** (fail closed). `bash` tool calls are deliberately **not**
inspected — a shell redirect cannot be classified reliably — so the
`_child_main_checkout_violation` placement scan and the finish gate remain the
backstop for that route, pinned by
`test_bash_tool_calls_are_not_inspected`.

**Wiring and report.** `_confinement_extension_path()` resolves
`../extensions/worktree_confinement.ts` from `implement.py` (`Path.resolve()`
follows the installed `~/.pi/agent/skills/implement` symlink), never from the
cwd. Both spawners append `-e <path>` after `--no-extensions` and return
`confinement_extension`; `phase_drive` copies it into the child's
`children_driven` entry for diagnosis. The pane transport carries the same
`-e` inside its `herdr agent start … -- <args>` list, so a pane-driven child
is held to the same pre-edit rule.

**Red `node` note.** The module is plain JavaScript imported from the `.ts`
entry point because this environment's Node is not built with TypeScript
support; the extension still loads normally in Pi (TS is a superset of JS).

**Tests.** `skill/implement/tests/test_worktree_confinement_extension.py`
drives the real handler through the Node harness against a stub
`confinement-check` (`IMPLEMENT_CONFINEMENT_CHECK`), covering allowed,
main-checkout, sibling-worktree, unusable-declaration, missing-checker and
unset-env scenarios, the `bash` limitation, `~` expansion, and the
"verdict is authoritative" anti-duplication pin; it also asserts both
spawners' argv and report field, the symlinked-install resolution, and the
drive-report entry. Harness tests skip cleanly when `node` is absent.


`phase_start` invoked from inside a linked worktree records
`report["confinement"] = {declared_root, actual_root, allowed, reason}` next to
the preserved `main_checkout_pre_check: {"verdict": "skipped", "reason":
"inside a linked worktree"}`. The linked-worktree skip keeps its exact shape
and reason string, so existing consumers are untouched; the verdict is
additive. `phase_start` never refuses on that record — the chokepoint in
`_main` does, before the phase runs — it reports the mismatch so callers (and
the drive driver) can see it.

### Tests

`skill/implement/tests/test_driven_confinement_guard.py` (real git fixtures via
`shared.git_sandbox`) pins: allowed inside the worktree, allowed for a
not-yet-created path inside it, refused in the main checkout, refused in a
sibling worktree, refused for five unusable values, the non-driven
pass-through, the chokepoint refusing before **every** phase function is
entered (phases, `StatusLifecycle` and `wl_add_comment` are mocked so
`assert_not_called` proves nothing mutated), and both `phase_start` verdict
records. The implement suite's `conftest.py` drops an ambient
`IMPLEMENT_WORKTREE_PATH` for every test: a suite run inside a driven child
inherits a declaration for *this* repository, and a test driving
`implement.main` against a throwaway fixture repository would otherwise be
refused by *who ran the suite* rather than by the code under test.

## Stale shared-package resolution gate (SA-0MVPI41SR008JYXL)

A worktree resolves a path-consumed workspace package (the reference case is
`@worklog/shared`) through its own `node_modules` link farm. When that farm is
missing or stale, the package resolves to the **main checkout's** build output
(`<main-checkout>/packages/shared/dist`), so the gate validates code the
worktree does not contain: a correct shared change false-reds
(WL-0MVK6S4HM005GBCO) and a broken one can false-green. The gate must never
report a verdict about the wrong code, so `finish` **fails closed** in one
narrow case instead of warning.

**One detector, two phases.** `_shared_resolution_check(worktree_path,
repo_root)` is the single source of truth for "does this worktree resolve the
shared package to its own `packages/shared`?". It returns
`{applicable, ok, package, expected_root, resolved_root, stale_dist}`;
`applicable` is `False` when the main checkout declares no such workspace
package (the degradation path) and a missing `node_modules` is *stale*, not
"not applicable". `start` reports it in the JSON report
(`report["steps"]["node_modules"]`, mirrored as `shared_resolution` /
`shared_resolution_ok`) and warns; `finish` uses the same helper to decide
whether to refuse.

**When `finish` refuses.** `_stale_shared_resolution(worktree_path, repo_root,
parent_branch)` fires only when **both** hold:

1. the worktree's change set touches `packages/shared/src/**` — uncommitted
   files *and* commits ahead of `parent_branch`'s merge-base
   (`_worktree_change_set_paths`), and
2. the resolution check is applicable and **not** `ok`.

Either condition alone is a no-op: an unchanged shared package never blocks a
worktree (a blanket hard-fail would block every item in a worktree created
before the fix landed), and a stale resolution is only a hazard for a change
the gate could not see. Repositories without the workspace shared package are
never refused.

The refusal runs **after the build and before the test gate**: `report[
"steps"]["shared_resolution"]` records the check plus `refused`, no gate run
happens, nothing is committed, the message names the stale
`<main-checkout>/packages/shared/dist` path and the remediation (re-run
`implement.py start` from the main checkout to refresh the idempotent link
farm, then rebuild and finish again), and the work item is released to `open`.

Regression pins: `skill/implement/tests/test_stale_shared_resolution.py`
(detector unit tests plus the `phase_finish` negative path, and the two
no-op companions — unchanged shared source and no workspace package) and
`skill/implement/tests/test_node_modules_link_farm.py` (the helper shared with
`start`). `docs/dev/probe_worktree_shared_resolution.py` is the repeatable
end-to-end probe: it seeds a throwaway workspace, applies a probe change to a
worktree's `packages/shared/src/**`, and runs the real
`run_tests.py --type full --scope full` in three places — the worktree with
the link farm (passes), the worktree with the pre-farm whole-directory
symlink (fails), and the unmodified main checkout (fails).

## Single-owner per-repository lock (WL-0MVPADZ1Z000FOSG AC5, SA-0MVPZG3IQ009IJMO)

`implement.py finish` serialises its main-checkout critical section (commit →
push → post-push fast-forward → worktree removal → post-push parent-branch
sync) with a
**per-repository exclusive advisory lock**:
`<main-checkout>/.worklog/locks/main-checkout.lock`. The mechanics live in the
shared helper `skill/shared/repo_lock.py` (`RepoLock`, beside
`process_semaphore.py` and the per-work-item `work_item_lock.py`), so the same
lock also guards the adjacent window in `start` that moves the shared ref.
Concurrency contract:

- **One finish per main checkout — a second waits once, bounded.** Ownership
  is a single non-blocking `flock(LOCK_EX | LOCK_NB)` when the lock is free:
  no measurable latency. When it is held, `finish` performs **one bounded
  internal wait** (default **900 s / 15 min**, `IMPLEMENT_FINISH_LOCK_TIMEOUT`
  seconds; `0` opts into fail-fast) instead of refusing immediately. The wait
  proceeds the moment the holder releases; only when the bound expires does it
  exit **non-zero** with a message naming the holder (work item id, PID, ISO
  start time, repo root, host — recorded in the lock file after acquisition),
  the lock path and the recovery step, and **without modifying the checkout or
  the work item** (no status write, no comment). Agents run `finish` **once**
  and let the internal wait absorb contention — they must not script retry
  loops (`for attempt …; finish; wait_for_job.py`) around it.
- **Bounded wait, never a hang, with progress.** While waiting, `finish`
  emits progress naming the lock path, the bound and the **current holder**
  (immediately on contention, then a heartbeat at most every 30 s), so an
  operator watching a long call sees who it is waiting for rather than an
  apparently hung process. The wait is always bounded by
  `IMPLEMENT_FINISH_LOCK_TIMEOUT`; on expiry the refusal states the deadline
  and still names the lock path, the holder and the recovery step. An
  indefinite wait is rejected outright (`RepoLock.acquire(timeout=None)` raises
  `ValueError`), so no code path can block forever.
- **Signal-safe while waiting.** `SIGINT`/`SIGTERM` are handled between retries:
  `implement.py`'s signal handler releases the per-work-item child lock, resets
  the item claim and exits cleanly (code `2`); the un-acquired lock descriptor
  is closed on any exception, so an interrupted wait leaves **no orphaned
  lock** and a later run acquires immediately.
- **No stale locks are possible.** The lock is the kernel's flock on the lock
  file's open file description, so a killed holder (SIGKILL included) releases
  it automatically — there is no PID bookkeeping to trust or clean up. Holder
  metadata is written for refusal messages **only**; it never decides
  ownership, so a lock file left behind by a crashed run cannot block anyone.
  The lock is also released on every in-process exit path (success,
  `RuntimeError` abort, escaping exception) via the `try/finally` around the
  critical section.
- **The adjacent `start` window is locked too.** `phase_start` refreshes the
  parent branch before forking a worktree, and that refresh fast-forwards the
  same shared local parent ref a finish moves. It takes the same lock
  (`_sync_parent_branch_locked`), **fail-open**: it waits at most
  `IMPLEMENT_START_LOCK_TIMEOUT` (default 30 s) and then skips the refresh with
  a warning naming the lock (`reason: "lock_held"`) — a start is never blocked
  or failed by a concurrent finish, and the base is then resolved from the
  published tip whenever the local branch is stale — see
  [Worktree base-ref resolution](#worktree-base-ref-resolution-start).
  The abort-path `_restore_repo_state` is deliberately unlocked: it runs in a
  process that may already hold the lock, and a dying process releases the
  lock itself.
- **The full-suite gate runs outside the lock (SA-0MWFJS3820032YB4).** The
dev-push hook's full suite is the gate that protects `dev`, and executing it
inside this critical section made every concurrent `finish` queue behind one
~5-minute window. `finish` therefore resolves the gate's **tree-keyed**
verdict for the would-be-commit tree *before* it takes the lock
(`resolve_prelock_full_suite_verdict`, run against
`run_tests(worktree, scope="full", fingerprint=<tree>)`); the push's
`--gate-commit` run then serves that verdict (`verdict=cached`) instead of
executing the suite. The lock covers only the mutations: commit →
fast-forward → push → ancestry assertion. A **red** pre-lock verdict aborts
before the lock — nothing is committed or pushed and the item is released to
`open`, **except** when the item's own commit is already published on
`origin/<parent>` (see *A red pre-lock verdict converges a published item*
below) or it is a tree-identical own-branch move (see below). The
guarantee is unchanged in both directions: the hook still binds
its verdict to the pushed commit's tree (a different tree is a cache miss and
the suite really runs), and a green pre-lock verdict is served *only* if the
step-3d assertion proves the commit produces that same tree. Two escapes
stand the pre-resolution down without weakening the gate: no would-be-commit
tree to bind to (`not_a_git_worktree`) and the hook's own
`TEST_SCOPE_SKIP=1`. The same run also records a **change-set** verdict, which
is what survives a lost push race — see
[A lost push race](#a-lost-push-race-does-not-re-run-the-full-suite-sa-0mwfjs9ol001zttc).
- **Observability.** `report["steps"]["main_checkout_lock"]` records the lock
  path, whether it was acquired, when, the configured bounded wait, how long
  the acquisition actually waited (`waited_seconds`) and the
  holder description when refused; `phase_start`'s
  `report["steps"]["sync_parent_branch"]` carries the same under `lock`.
  `report["steps"]["full_suite_prelock"]` records the pre-lock verdict: the
  tree it is bound to (`fingerprint_kind="tree"`), `verdict`, whether it was
  executed or served (`cached`), the tooling, `seconds` and `lock_held`
  (always `false` — the suite never runs inside the lock). `scripts/hygiene_check.sh` reports a held lock
  (`check_main_checkout_lock`) and any **tracked-file deletions** in the main
  checkout (`check_tracked_deletions`) in both human and `--json` output,
  reusing its existing git-status dirty-checkout detection.
- **A tree-identical own-branch ref move is a parallel finish, not
  infrastructure (SA-0MX4SK81O004QV5Y).** A guarded root's own checked-out
  branch is deliberately monitored, so a duplicate `finish` racing this run's
  pre-lock suite surfaces as a `moved ref refs/heads/wl-…` live-repo mutation,
  which `_gate_failure_kind` would otherwise classify `reason:
  infrastructure`. When that move is the **sole** mutation, it is this
  checkout's **own** branch, and the moved-to commit's tree equals the
  would-be-commit tree the verdict is bound to, the verdict is reclassified
  `verdict: "concurrent_finish"`: `finish` continues into the ordinary
  commit path instead of aborting to `open`. The entry records the `ref`, both
  commits and both trees, and (when the caller knows the item id)
  `attributable` — whether the moved commit's message names the item. If the
  parallel run's commit already landed on `origin/<parent>`, the run converges
  as `already_pushed` rather than refusing for a no-commit race. Every other
  shape — a **different** tree, working-tree churn, or a main-checkout
  mutation — keeps the red abort, and a different-tree move has both trees
  named in its detail so the mismatch is diagnosable without re-running git.
  The reclassified path never claims "nothing was committed or pushed": the
  parallel run may well have published the tested content.
- **A red pre-lock verdict converges a published item (SA-0MXNMJ96N0018JV1).**
  Before resetting the item to `open`, the pre-lock failure path checks the
  already-published state (`_published_item_commit_convergence`): a candidate
  commit either supplied by the verdict (a reclassified parallel finish's
  `new_commit`) or the newest commit on the freshly fetched
  `refs/remotes/origin/<parent>` whose message references the work item. It
  converges **only** when the commit both attributes to the item
  (`_commit_message_references`, fail-closed) and is positively remote-verified
  on `origin/<parent>` (`_commit_is_on_origin_dev` — a failed fetch or
  unresolvable ref never converges). On convergence the item is moved to the
  terminal `completed`/`in_review` state with a comment naming the commit and
  target, `report["success"]` is `true`, `report["hash"]` names the commit,
  and `report["steps"]["full_suite_prelock"]["converged_published_commit"]`
  records `commit`, `source` (`caller_candidate` or `origin_parent_log`),
  `target` and `origin_tip`. Otherwise — nothing attributable published, the
  genuine red-suite abort — the item is still reset to `open` and the worktree
  is not converged. Because the converged item is terminal, the drive's
  failure reconciliation (`_reconcile_finish_failure`) records it as
  `terminal-reconciled` instead of resetting the child's worktree to `dev`
  (`reset-for-retry`); this closes the pushed-then-prelock-red / drive-reset
  shape where work already on `dev` was re-dispatched from scratch.

The flock pattern mirrors `skill/shared/process_semaphore.py` (kernel-released
locks, holder metadata for messages only). Regression pins:
`skill/shared/tests/test_repo_lock.py` (bounded wait, timeout message,
metadata-never-trusted, context-manager release),
`skill/implement/tests/test_finish_main_checkout_lock.py` (contention, holder
metadata, SIGKILL crash release, cross-checkout independence, `phase_finish`
refusal/success, hygiene script JSON + human output) and
`tests/test_implement_finish_concurrent_orphan.py` (dev-ref window scenarios,
including the bounded-wait timeout message and the `start` refresh window).

## Worktree base-ref resolution (`start`)

`phase_start` forks the child worktree from the **published tip**, not from a
possibly-stale local parent branch (SA-0MWFFX49M0016KOK / AH-0MWFF40700014EE2):

- **Equal to `origin/<parent>` → local branch.** When the local parent branch
  equals the fetched `refs/remotes/origin/<parent>` (an in-sync checkout, or a
  refresh that just fast-forwarded it), the worktree forks from the local
  branch — it *is* the published tip.
- **Otherwise → `refs/remotes/origin/<parent>`.** When the local parent branch
  differs from the published tip — **behind-only**, **ahead-only** or
  **diverged** — the worktree forks from the remote-tracking ref. This is
  always graft-safe (the new branch contains no unpushed local commit) and
  always carries the published commits, so a driven child starts on the
  published base and needs no manual rebase before its first changed-scope
  gate (AC3).
- **Never force-update the local ref.** A diverged (or ahead-only) local parent
  is left exactly as it is for the operator to reconcile; `start` only chooses
  a different base.
- **Fail-open.** A failed fetch or a missing `refs/remotes/origin/<parent>`
  leaves the local branch as the base, exactly like the Step-6.5 refresh's
  offline contract — a start is never blocked by an unreachable remote.

`report["steps"]["worktree_base"]` records the decision:
`{method: "local_dev" | "origin_fork", ref, base, reason, skipped_local,
ahead, behind, refresh}` where `refresh` is `{method, reason}` copied from the
parent-branch refresh (`{"synced", null}` for a completed fast-forward, or
`{"skipped", "lock_held"}` and friends). `reason` is one of `refresh_synced`,
`in_sync`, `fetch_failed`, `no_remote_tracking_ref`, `behind_remote`,
`ahead_only`, `diverged` or `local_not_published` (counts unavailable);
`skipped_local` is `true` only for `origin_fork`. The start/resume worklog
comment names the same base ref and, when the local branch was skipped, its
`reason` plus the `ahead`/`behind` counts — and, when the refresh itself did
not run, the skip reason (`refresh skipped: lock_held`), so a deliberate
`origin` fork is never confused with a failed refresh. `git_worktree_add` accepts a fully-qualified
remote-tracking base ref; `--track` still records
`branch.<new>.merge = refs/heads/<parent>`, so `finish`'s push-to-`dev` path is
unchanged.

### Unpushed-commit attribution (`start`)

A graft-safe `origin` fork still leaves foreign commits on the local branch,
and the operator must eventually reconcile them. So that this is **one step**
instead of a manual log trawl, an origin-fork start whose local branch is
**ahead** of (or **diverged** from) the published tip scans the commit
**subjects** of `origin/<parent>..<parent>` for work-item ids
(`_unpushed_dev_commits`, via `WORK_ITEM_ID_RE`) and records them in
`report["steps"]["worktree_base"]["unpushed_commits"]`:

```jsonc
[{"sha": "…", "short_sha": "…", "subject": "fix: … (SA-0M…)",
  "work_items": ["SA-0M…"]}]
```

The start/resume worklog comment then carries an `Unpushed dev commits: N … —
owning work items: …; reconcile with scripts/reconcile-unpushed-dev.sh`
line. The scan is best-effort: an unreadable log leaves the field absent and
never fails the start, and a commit whose subject names no work-item id is
reported as `no work-item id in the subject` rather than dropped. The refused
branch (retained as a defensive path) names the same owners.

## Main-checkout dev-commit guard (SA-0MWM8XZNI0028SRU)

The published-tip invariant above assumes the main checkout's `dev` is only
advanced by a **fast-forward** from an already-pushed tip. A commit made
directly on `dev` in the main checkout — by an ad-hoc agent session or a skill
helper — poisons the shared ref: `implement.py start` then refuses every new
worktree until the foreign commits are reconciled. Three cooperating guards
close that path, sharing one policy and one operator override:

1. **The skill commit helpers refuse.** `audit`'s
   `_commit_config_remediation` and its `_run_remediation_loop` caller, plus
   `code-review`/`code_review`'s `_commit_changes`, call
   `skill/shared/main_checkout_guard.py::main_checkout_dev_commit_refusal`.
   They create **no commit** when the target is the main checkout on `dev`.
   In the remediation loop the refusal skips **only** the ruff config edit and
   the commit that would follow it: the `while` loop that would apply the edit
   never starts (`remediation_allowed` is false), so the working tree stays
   untouched — but the function does **not** return early, so the
   non-committing bookkeeping described below still runs.
2. **`.githooks/pre-commit` refuses at commit time.** A zero-width window —
   the commit is never created — for any `git commit` (including an ad-hoc
   agent commit the helpers never saw). Installed/refreshed idempotently by
   `scripts/install_pi.sh` beside the pre-push hook; carry the
   `# worklog:pre-commit-hook:vN` marker.
3. **`scripts/reconcile-unpushed-dev.sh` makes recovery one step.**

**A remediation refusal suppresses the commit, not the remediation phase**
(SA-0MX36XCJE0088IGL). Only the parts that would mutate the working tree are
skipped — the `apply_ruff_remediation` config edit, `_commit_config_remediation`
and `git add`/`git commit`. Everything that only writes worklog state still
runs: the audit runner's tracked-work-items block (which reuses an existing
candidate-false-positive chore or mints one), the waiver marking
(`_apply_audit_waivers`), the fail-safe demotion of untrackable findings and the
post-loop fingerprint. The consequence is the invariant of
SA-0MVZNECSD005XB42 AC2, here holding **regardless of the checkout the audit was
launched from**: a passing audit reuses the existing CFP chores instead of
minting duplicates and does **not** re-arm `needsProducerReview`. The refusal
is recorded in the remediation results as `remediation_refused` and printed to
stderr, so the skip is visible without being mistaken for a skipped phase. The
invariant is covered executably by
`skill/audit/tests/test_audit_runner_cfp_dedup_waiver.py::TestPassingAuditFlagGatingEndToEnd`
(`test_refused_remediation_tracked_cfp_writes_no_producer_flag`,
`test_refused_remediation_untracked_cfp_creates_one_chore_and_flags_once`) and
by
`skill/audit/tests/test_audit_runner_remediation.py::TestRemediationLoop::test_refusal_skips_config_edit_and_commit_but_keeps_chore_tracking`.

Both the Python guard and the hook detect the **main checkout** with
`git rev-parse --git-dir` = `--git-common-dir` (a linked worktree has a
distinct git-dir) and the current branch with `git symbolic-ref --short HEAD`
(a detached `HEAD` is never `dev`). They fail **open** on an unresolved state
and allow an **unborn** branch, so a fresh project's initial commit is never
blocked. The policy never fires on legitimate operations: `finish` commits in
a linked worktree, its post-push fast-forward is not a commit, and `wl sync`
commits in a detached temporary worktree on `refs/worklog/data`.

**Operator override.** A deliberate hot-fix on `dev` in the main checkout
remains possible via `ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1` (read by both halves)
or the git-native `git commit --no-verify`.

### Recovering from unpushed `dev` commits

```bash
# Show origin/dev..dev with the owning work item(s) parsed from the subjects.
scripts/reconcile-unpushed-dev.sh --list
scripts/reconcile-unpushed-dev.sh --list --json   # machine-readable

# Publish the commits (the default, non-destructive action).
scripts/reconcile-unpushed-dev.sh --push --yes

# Or discard them — destructive; the helper requires `--yes` (or an
# interactive 'reset' confirmation) and refuses on a non-interactive stdin.
scripts/reconcile-unpushed-dev.sh --reset --yes
```

With no action flag the helper is interactive (push is the default choice);
with a non-interactive stdin it is **list-only** so a piped run never mutates
the ref. `git fetch origin dev` grounds the comparison on a current tip; a
failed fetch falls back to the last-known `origin/dev`, matching the offline
contract of `_resolve_start_base`. The helper never force-pushes and only
ever operates on `dev`.

The parent-branch refresh (`_sync_parent_branch`) reports the same `ahead` /
`behind` counts (via `git rev-list --left-right --count`) on every safe-skip
path where they are computable — `dirty_working_tree`, `fetch_failed`,
`cannot_determine_branch`, `diverged`, `merge_failed` and
`diverged_or_checked_out` — alongside its `reason` and `warning`. Counts are
best-effort: an unavailable count leaves the field absent and never fails the
refresh.

## Measuring finish lock contention (SA-0MWFK10NH006QI7E)

The epic's outcome is a measurable property, not a claim: **under a 6-way
concurrent `finish` fan-out no session spends the majority of its wall-clock
blocked on the per-repository lock** (median lock wait < 60 s, no single wait
> 5 min). `scripts/measure_finish_contention.py` verifies it from recorded data
and is reproducible on demand — no throwaway analysis script is needed to
re-check the epic.

```bash
# "Before": re-derive the 2026-11-13 baseline with the same bucketing.
python3 scripts/measure_finish_contention.py session \
    --since 2026-11-13T00:00:00Z --until 2026-11-14T00:00:00Z \
    --project AI_Hell-.worklog-worktrees --json

# "After": the post-fix window (name the sibling fixes in effect).
python3 scripts/measure_finish_contention.py session \
    --since 2026-11-14T00:00:00Z --project .worklog-worktrees --json

# The 6-way fan-out: six concurrent finishes through the real lock.
python3 scripts/measure_finish_contention.py fanout --count 6 --json
```

The session mode reuses the parsing helpers in `scripts/measure_slot_wait.py`
(SA-0MW7C69KU008ZT5K) — one definition of a wait sample, no second analyser.
A session counts when its **first** record falls in the window and it ran an
implement command (`--all-sessions` lifts that filter).

### Metric definitions (identical before and after)

| Metric | Definition |
|---|---|
| wall-clock span | `max(last record) - min(first record)` over the selected sessions |
| summed session time | sum of each session's own span; effective parallelism = summed / wall-clock spans; peak concurrency = maximum overlapping spans |
| bash-wait share | summed `bash` tool-call duration / summed session time |
| buckets | each bash call classified once: `wait_for_job` → `own_finish` → `scoped_tests` → `polling` → `other` |
| lock refusals | `Another run holds the repository lock` in a *run-source* result (`implement.py`, `wait_for_job.py`, `git push`); echoes from `grep`/`cat`/probes are filtered out |
| lock-wait sample | reported `waited_seconds` / `Acquired the repository lock … after N s` (bounded-wait era), else a retry loop's duration, else the gap from a fail-fast refusal to an **immediately** retried finish (work done in between is not a wait) |
| rebase event | a `non-fast-forward` marker in a run-source push result |
| full-suite gate run | a distinct `run_tests: gate-subject pushed=<sha>` (de-duplicated by sha) |
| no-op session | a session shorter than 120 s with no bash call — the drive retry that spawned and immediately gave up (visible when `--all-sessions` includes it) |

The verdict evaluates the parent's three thresholds; a window with fewer than
`--min-samples` (default 3) lock-wait samples is reported `inconclusive`, never
as a hard pass or failure.

### The synthetic fan-out

Natural sessions only reach the target concurrency intermittently, and after
the four sibling fixes landed the post-fix corpus is still thin — so the
fan-out is made reproducible instead of hoped for. `fanout` drives the **real**
`phase_finish` in N concurrent threads against one main checkout: the
per-repository `flock`, the bounded wait and the whole finish ordering are the
production ones. Only the external boundaries are stubbed — the pre-lock full
suite to the recorded baseline duration (326 s, so each session is genuinely
inside its expensive phase at the same moment, synchronised on a barrier) and
the locked mutating window to 15 s (deliberately conservative; a real push
completes in seconds). Each session's lock wait and measured lock hold are
reported, and the same three thresholds decide `pass`/`fail`.

### Recorded evidence

The measurement is committed as
[`docs/dev/finish-contention-measurement.json`](finish-contention-measurement.json)
(`before`, `after`, `after_all_fixes` and `fanout` sections plus the findings).
It is reproduced with the commands above and pinned by
`tests/test_measure_finish_contention.py`.

| Metric | Before (2026-11-13) | After (2026-11-14 onward) |
|---|---|---|
| implement sessions measured | 38 | 109 |
| summed session minutes / wall-clock minutes | 1210 / 519 (2.33x) | 4042 / 6580 (0.61x) |
| bash-wait share | 72% | 62% |
| `wait_for_job` bucket | 418 min (34%) | 816 min (20%) |
| lock refusals | 47 | 2 |
| lock-wait samples (median / max) | 8 (70 s / 2142 s) | 2 (0 s / 0 s) |
| sessions majority-blocked on the lock | 2 | 0 |
| non-fast-forward rebase events | 28 | 23 |
| full-suite gate runs | 2 | 4 |
| 6-way fan-out lock wait (median / max) | — | 37.5 s / 75.2 s |
| fan-out effective parallelism | — | 5.46x |

**Which sibling fixes were in effect for the "after" window:**
SA-0MWFJS3820032YB4 (dev-push full suite resolved before the lock, landed
2026-11-13T23:57) covers the whole window; SA-0MWFJS9OL001ZTTC (lost-push-race
change-set verdict, 2026-11-18T04:42), SA-0MWFJSCPT005BO2R (no no-op drive
spawn, 2026-11-18T10:51) and SA-0MWFJS65O005JMJF (one bounded internal finish
wait, 2026-11-18T13:02) cover only its tail. The `after_all_fixes` window
(2026-11-18T13:03 onward) has one session, so the fan-out — not the natural
corpus — is what evidences AC1.

The absolute "before" totals differ from the ad hoc 2026-11-13 figure
(668 min summed over 388 min for 36 sessions) because this harness fixes the
window on a session's first record and spans the whole UTC day; its own
re-measured before numbers are the apples-to-apples comparison point. The
sessions-before-the-bounded-wait refusals (2) in the "after" window are from
runs that started before that fix landed — they are recorded, not hidden. No
follow-up work item is needed for the epic's outcome ACs; a later re-run of the
`session` mode on a real post-fix corpus would strengthen the natural-session
evidence.

## Verified reversible local-dev sync and post-push ancestry assertion (SA-0MVPZG7A0000N66U)

**The dev-push gate's subject is the pushed commit, and the push runs from the
worktree that holds it (SA-0MVTFMB7K002Y1F3).** `.githooks/pre-push` forwards
git's `<local_sha>` as `run_tests.py --gate-commit <sha>`, so the gate resolves
a clean checkout of the pushed commit and measures that tree
(SA-0MVTRBT50005DUEH). `phase_finish` Step 6 therefore calls
`git_push_to_dev(worktree_path, …)` — never the main checkout — so the gate can
always materialise the pushed commit. A pre-push subject guard
(`_assert_push_subject`) refuses the push with `PushSubjectMismatchError` when
the worktree cannot hold the pushed commit (missing, not a git working tree,
its `HEAD` is a different commit, or it has tracked uncommitted changes that a
recovery rebase cannot carry); the message names the commit, branch, worktree
and actual `HEAD`, so a checkout holding a different commit can never silently
gate the wrong tree. The non-fast-forward recovery re-establishes the same
subject: it fetches and rebases inside the worktree, recomputes the rewritten
commit **there**, guards again and retries `git_push_to_dev(worktree_path, …)`
— so the rebased replacement hash, not the pre-rebase commit, is what the gate
measures.

On success `git_push_to_dev` logs the hook's `stderr` (so "the gate ran" is
visible) and one structured line:

```
dev-push gate evidence: root=<cwd> head=<sha> pushed=<sha> full-suite=<classification>
```

The classification is derived from the **read-only** test cache for the pushed
tree, never from wall-clock: a valid full-suite entry already present before the
push ⇒ `cached`; none before but one after the push ⇒ `executed`; still none ⇒
`no-evidence` (warned — never silently reported as green). The same dict is
exposed as `report["steps"]["push"]["gate_evidence"]` (`root`, `head`,
`pushed`, `full_suite`) for `--json` consumers. The evidence path executes no
test command and never turns a gate-accepted push into a failure.

**Cache compatibility.** Cache keys stay path-independent. A linked worktree
shares its main checkout's cache namespace (SA-0MVEJIRZ60017H4V):
`cache_dir()` resolves it to the main checkout's `.worklog/cache` (or
`<git-common-dir>/test-cache` when the main checkout has none), so either
checkout's entries are visible to the other at the same git state. The gate's
verdict is **tree-keyed** (command + the pushed commit's tree SHA with
`fingerprint_kind="tree"` — SA-0MW7C6BMZ00931JG), so it is the same entry a
tree-keyed finish gate records for that tree and either consumer reuses the
other's verdict. `.githooks/pre-push`'s `mirror_suite_cache` (a worklog-package
template) still copies any entries the fresh worktree cache holds that the
main checkout's cache lacks; with the unified namespace that copy is a no-op
for linked worktrees but remains harmless for other layouts.

## Batched dev-push gate: opt-in merge queue (SA-0MXP8JZKW001CBSW)

The default dev-push gate runs one full-suite verification per pushed item. An
opt-in serialised merge queue
([`docs/dev/merge-queue.md`](merge-queue.md)) batches the gate instead: with
`IMPLEMENT_MERGE_QUEUE=1`, `finish` commits the item and enqueues its branch in
`.worklog/merge-queue.json` instead of pushing to `dev`, and the lander
(`skill/implement/scripts/merge_queue.py drain`) merges the queued commits onto
`origin/dev` in deterministic order (arrival time, then item id), runs the full
suite **once** against the merged result, asserts the gated tree hash equals
the landed tree hash, pushes the merged commit, and then marks every landed
item `in_review` with a comment recording the batch id, gated/landed tree and
gate-run count. On a red batch the failing item is identified by deterministic
prefix replay/bisect and only that item is reset to `open`; the remaining items
are re-merged, re-gated and landed. A tree mismatch fails closed: nothing is
marked `in_review` and the entries stay queued. The same full-suite commands,
assertions and gate verdict apply — only the number of gate runs per landing
batch changes.

**Deferred-test batch remediation (SA-0MY1K58OI0007OPT).** This is the
supported flow for landing several remediated items with one full-suite run at
the end: run each item's `finish` with `IMPLEMENT_MERGE_QUEUE=1` (changed-scope
validation still runs; the pre-lock full-suite resolution skips with
`skipped_reason=merge_queue_deferred` and no per-item full suite runs), then
run `python3 skill/implement/scripts/merge_queue.py --json drain` once. The
lander provisions the merged batch worktree's gitignored dependencies
(`node_modules` link farm, nested links, workspace shared build) so the test
runner resolves, runs its gate with `--fingerprint <gated-tree>` so the verdict
is cached tree-keyed and the pre-push hook serves it instead of re-running the
suite, pushes from an ephemeral non-protected branch so the branch-policy gate
passes without a bypass env var, and writes worklog transitions through valid
`wl ... --json` invocations. Regression pins:
`skill/implement/tests/test_merge_queue.py`; design and operator decision:
`docs/dev/merge-queue.md`.

## A lost push race does not re-run the full suite (SA-0MWFJS9OL001ZTTC)

`dev` is a shared ref, so concurrent finishes lose the non-fast-forward race
routinely. `finish` then fetches, rebases the feature branch onto the advanced
`origin/dev` and retries the push. That rebase rewrites the commit, and the
rebased commit has a **new tree** — which missed the tree-keyed gate verdict
and re-executed the whole suite *inside* the main-checkout lock, once per lost
round (observed: 21 rebase events in one batch; ~5.4 min per round on AI_Hell,
~18 min on tce-the-rising).

The test cache therefore carries a second namespace,
`fingerprint_kind="change_set"`: the SHA-256 of the **complete patch** the
change set contributes (`skill/test_cache.py`,
`compute_change_set_state()`). Every tree-keyed run also stores its verdict
under that key, and a tree-keyed lookup that misses is retried under it — so
the post-rebase gate run serves the verdict measured before the race
(`verdict=cached fingerprint_kind=change_set reused_from_tree=<measured tree>`)
and a lost race costs seconds.

What makes the reuse *evidence* rather than a guess:

- The patch is computed **tree-to-tree** (`git diff --full-index <base>…<target>`)
  with pinned diff flags, so it records every changed path, the pre-image and
  post-image object ids and every hunk — a change in our own work, or an
  upstream change to a file the patch touches, changes one of those ids and
  therefore the key. Two identical keys describe the same patch applied to the
  same pre-image content; only *other* files may differ between the two trees,
  and those come from a base that was itself gate-green when it was pushed.
- The base is `merge-base(HEAD, <parent ref>)` — the parent the patch was
  applied to — independent of whether `HEAD` is the pushed commit (the gate's
  case) or the parent branch holding the uncommitted change set (the pre-lock
  case), which is why both sides derive the same key.
- An **empty** change set (tree equals base) is never keyed: one shared empty
  key would serve one verdict for every no-op change set.
- A tree-bound entry is never written *silently* for a tree the suite did not
  measure. A change-set hit mirrors the verdict under the pushed tree's key
  (so post-push verification and the audit find it), stamped
  `verdict_origin="change_set_reuse"` with `measured_tree` — the tree the
  suite actually ran against — and the original `completed_at`, so its
  lifetime is not extended and it is never read as directly executed
  evidence.
- Consumers that look for the gate's evidence follow the same order —
  tree-kind, then change-set kind, then the legacy loose-worktree key — so
  `_resolve_post_push_verification` (which refuses the terminal transition on
  `missing`) and `_full_suite_cache_present` (executed-vs-cached
  classification) accept a change-set-served push instead of misreporting it.
  The push's `gate_evidence` also carries the entry's provenance —
  `fingerprint_kind`, `verdict_origin`, `measured_tree` and the recorded
  `change_set_base_commit` / `change_set_base_tree` / `change_set_target_tree`
  — so a recovered rebase records which trees its reused verdict was measured
  between (SA-0MXP8JWJN002T3XA AC1).

**The reuse proof is fail-closed (SA-0MXP8JWJN002T3XA).** A matching patch
key is necessary but not sufficient; before serving the change-set verdict (or
its tree mirror) `test_cache.change_set_reuse_refusal()` proves:

- the verdict's **recorded base commit** (`change_set_base_commit`) is an
  **ancestor of the pushed commit** (`git merge-base --is-ancestor`) — a
  rewritten or unrelated history never inherits a verdict;
- the **pushed tree covers the recorded change set** (identical patch
  fingerprint and paths) — a pushed tree that differs from the measured change
  set is refused;
- when the pushed tree **differs from the measured tree** (the rebased case),
  every incoming commit between the recorded base and the current base has a
  **recorded green full-suite gate verdict measured on its own tree** — only
  commits gated green on dev count as already-verified. A missing verdict, a
  red verdict, or a reuse mirror measured on another tree does not count.

Anything unprovable is a miss and the suite executes. A tree-keyed mirror
(`verdict_origin="change_set_reuse"`) is inherited evidence, not a direct
measurement: it is re-verified by the same proof on every read, and
`_resolve_post_push_verification` refuses a mirror whose proof no longer
holds (reported as `missing`, never green). Per-command closure reuse
(`fingerprint_kind="command_closure"`) is a separate, content-addressed proof
for one command's inputs and is not gated on the incoming-commit range. Its
tree-keyed mirror keeps the original `completed_at` (no extended lifetime), so
a lost-push-race re-gate plus verification can outlast the cache TTL
(SA-0MXT66PDA001PCFU): post-push verification reads such an expired green
mirror through the explicit opt-in
`query_cached(..., allow_expired_closure_reuse=True)` path and accepts it only
when `command_closure_reuse_refusal()` recomputes
`compute_command_closure_digest(worktree_path, command, target_tree=<pushed
tree>)` and it equals the recorded `command_closure`. A mismatch, an
unresolvable closure, a red verdict or an expired entry with no closure proof
stays `missing`/`red` (fail closed); every other reader keeps the default
expiry behaviour.

Regression pins: `tests/test_test_cache.py` (`test_change_set_fingerprint_*`,
`test_run_cached_serves_a_change_set_verdict_after_a_rebase`,
`test_run_cached_never_serves_a_change_set_verdict_for_a_different_patch`,
`test_empty_change_set_is_never_keyed`) and
`tests/test_pre_push_gate_reuse.py`
(`test_rebased_push_is_served_from_the_change_set_verdict`,
`test_rebased_push_with_a_content_change_still_executes`,
`test_post_push_verification_accepts_a_change_set_served_push`,
`test_change_set_reuse_refused_when_recorded_base_is_not_an_ancestor`,
`test_change_set_reuse_refusal_names_every_fail_closed_reason`,
`test_tree_mirror_is_reverified_and_refused_when_its_base_is_not_ancestor`,
`test_unverified_incoming_dev_commit_refuses_change_set_reuse`,
`test_red_incoming_verdict_does_not_count_as_gated_green`,
`test_incoming_verdict_measured_on_another_tree_does_not_count`,
`test_post_push_verification_refuses_a_change_set_verdict_whose_base_is_not_ancestor`).

**The change-set reuse only hides the *cost*, never the *build staleness***
(SA-0MWMRHW01009Q22Q). When the change-set fingerprint **also** differs — the
concurrently landed commit edited the same hub file the item did, so the
patch's pre-image ids differ — the key misses and the suite really re-runs.
Run against an unbuilt rebased tree, that suite can false-red with
`TypeError: <new export> is not a function` (the source export exists, the
gitignored `packages/shared/dist` does not). The recovery therefore rebuilds
the rebased worktree before the retry push (see
[the push-robustness list](#bounded-leaf-push-loop-already-landed-short-circuit-and-push-outcomes-sa-0mw22semv00230o5-ac2ac3ac4ac5ac6ac7)),
and a built-tree freshness guard rebuilds whenever `HEAD^{tree}` moved since
the last build. The invariant is **never report a source-level failure for a
tree you did not build**: with the rebuild, a *miss* is measured on a built
tree, so the verdict is trustworthy without re-running the suite on every
rebase (which would undo this reuse's 5–18 min saving). A stale-dist symptom
that survives the rebuild is diagnosed as a build/resolution problem naming
`packages/shared/dist`, never attributed to the pushed change set.

The post-push fast-forward of the main checkout's local parent branch is
**main-checkout hygiene only** (it keeps the next worktree's base up to date;
its git steps run hooks-disabled — see
[Hook-free main-checkout hygiene](#hook-free-main-checkout-hygiene-sa-0mx9foyp2003i05z)),
never the gate subject, and may be skipped safely while the push and the
ancestry assertion remain authoritative. Crucially (WL-0MWFKDH78002T2CR
AC1/AC2) it runs **only after ``git push`` reports success**: advancing local
``dev`` to an about-to-be-pushed commit opened a write-then-restore window in
which a concurrent ``start`` resolved ``dev`` to the unpushed tip and
permanently grafted another item's commit onto its branch. The advance is
deferred until the commit is a known ``refs/remotes/origin/dev`` tip, so a
failed/refused push leaves local ``dev`` **provably unchanged** from its
pre-finish value (``restore` reasons report ``no_advance_to_undo``), and
``phase_start`` independently forks from the published
``refs/remotes/origin/dev`` whenever the local ``dev`` is not that tip
(``_resolve_start_base``, see
[Worktree base-ref resolution](#worktree-base-ref-resolution-start)). The
three cooperating guarantees, all
inside the per-repository lock where the push runs:

| Step | Helper | Report key | Guarantee |
|---|---|---|---|
| Pre-push deferral | *(no git call)* | `report["steps"]["local_dev_fast_forward"]` = `method: deferred`, `advanced: False` | Local `dev` is never touched while a push is in flight; the restore paths find nothing to undo (`no_advance_to_undo`) |
| Post-push advance | `_fast_forward_local_dev_for_push` | `report["steps"]["local_dev_fast_forward"]` | `git merge --ff-only` only (never a rewrite), after push success; records `pre_advance_tip`; refuses loudly when the advance would be unsafe |
| Push-failure state | `_restore_local_dev_after_failed_push` | `report["steps"]["local_dev_restore"]` | Reports `no_advance_to_undo` on every failed push — local `dev` never moved |
| Post-push verification | `_assert_commit_on_origin_dev` | `report["steps"]["ancestry_assertion"]` | Finish succeeds only when the pushed commit is an ancestor of `refs/remotes/origin/dev` |

### The advance is verified and deferred

- **Fast-forward only, never a rewrite.** Local `dev` is moved with `git merge
  --ff-only` (first onto `refs/remotes/origin/dev`, then onto the finish
  commit); no local commit is discarded and no history is rewritten.
- **Deferred until after the push succeeds.** Step 5 of the run records a
  deferral (`method: "deferred"`, `advanced: False`) instead of touching
  local `dev`; the advance executes in the post-push step (Step 6a.5) — after
  `git push` reported success, the ancestry assertion and the read-only
  verification passed (WL-0MWFKDH78002T2CR AC1). A non-fast-forward recovery
  records the same deferral on its `retry` entry rather than advancing
  mid-push.
- **Refuse rather than silently skip** (post-push). The previous broad
  `except` could disable the whole fast-forward without a trace. Every unsafe
  precondition now returns `method="refused"`, a loud warning naming the refs
  and hashes, and a machine-readable `reason`: `fetch_failed`,
  `no_remote_tracking_ref`, `checkout_failed`, `local_dev_diverged` (local
  `dev` carries commits the remote does not have, or cannot fast-forward to
  the remote tip), `commit_not_based_on_remote_tip` (a sibling landed
  first) and `git_step_timeout` (a hygiene git step timed out; its process
  tree was killed and reaped — see
  [Timed-out hygiene step reaping](#timed-out-hygiene-step-reaping-sa-0mx9fp00f005sb0f)). A refusal never fails the finish: the post-push ancestry assertion
  remains authoritative, and the Step-8 parent-branch sync is a safe-skip
  backstop.
- **Deferred after the recovery rebase (WL-0MWFKDH78002T2CR AC1).** When a
  sibling moved `dev`, the non-fast-forward recovery rebases the feature
  branch onto `origin/dev`; its fast-forward for the rebased commit is
  **deferred** (recorded as `report["steps"]["local_dev_fast_forward"]["retry"]`
  with `advanced: False`) — the retry push may still fail, so the single
  post-push advance in `phase_finish` owns the movement. The deferral is
  recorded and never fails the finish.
- **Nothing to reverse on a failed push.** Every push-failure path
  (`PushTimeoutError`, `PushNonFastForwardError`, a plain push failure)
  calls `_restore_local_dev_after_failed_push`, which reports
  `no_advance_to_undo`: local `dev` was never moved, so there is no
  write-then-restore window for a concurrent `start` to observe — the 2026-10-25
  orphan and the 2026-11-13 graft are both structurally impossible.
  The restore helper is retained (and still reachable as the failure-path
  record surface) for any future write that would need an undo.
- **Own churn is still attributed — narrowly, and post-push.** The post-push
  fast-forward's file churn is recorded as `own_churn` so the main-checkout
  guard's pre-worktree-removal verify never aborts on it
  (WL-0MVPADZ1Z000FOSG AC3/AC4), but only paths *observed dirty in this
  checkout* qualify: unobserved diff paths are reported as `not_observed`
  diagnostics, a non-main-checkout root allow-lists nothing, and a deletion is
  never allow-listed (see
  [the attribution contract](#attribution-contract-own_churn)). The pre-push
  verify sees an untouched checkout (own churn empty — the advance is
  deferred), so a foreign mutation there still aborts.

### The post-push ancestry assertion fails closed

`_assert_commit_on_origin_dev` refreshes `refs/remotes/origin/dev` (best
effort — the push already updates it), resolves the commit to its **full**
40-character hash (short hashes are display-only and unsafe to assert with)
and requires `git merge-base --is-ancestor <commit> refs/remotes/origin/dev`
to succeed. Anything else raises `AncestryAssertionError` (a `RuntimeError`
subclass, so `phase_finish`'s existing handler resets the item to `open`):

- the commit or the remote-tracking ref cannot be resolved → publication
  cannot be verified;
- the commit is not on the remote branch → it did not land.

This closes the false-positive shape of the 2026-10-25 incident: the
non-fast-forward recovery rebases and rewrites the commit hash, so a success
signal from the push alone can describe a commit the remote never received.
The assertion is evaluated against the hash that was actually pushed (the
rebased one when recovery ran), and the refusal comment names the resolved
commit, the target ref and its tip, the reason, and the retained branch and
worktree.

### State left behind by a refusal, and the recovery path

| Refusal | State left behind | Recovery |
|---|---|---|
| Lock held by a live run | Checkout and work item byte-identical (no status write, no comment) | Read the holder from the message / `report["steps"]["main_checkout_lock"]` / the lock file; re-run `finish` when it completes. A dead holder's lock file does not block anything — the kernel released the flock. |
| `AncestryAssertionError` | Worktree + feature branch retained, item `open`, refusal comment posted | Rebase the branch onto `origin/dev`, push it, re-run `finish` on the retained worktree (idempotent: it re-verifies commit → ancestry → status) |
| Non-fast-forward recovery failed | Same state; the recovery comment carries the commit, branch, worktree and rebase/push commands | Resolve the rebase conflicts (or push manually), then re-run `finish` |
| `local_dev_diverged` on the advance | Local `dev` untouched by this finish; the commit is pushed from the feature branch and verified afterwards | Inspect `git -C <main> log --oneline origin/dev..dev`; publish those commits (or merge them into `origin/dev`) before re-running, or deliberately `git reset --merge origin/dev` if stale — never `--hard` |
| Push failed / timed out | Worktree retained, item `open`, local `dev` restored to `origin/dev` | Re-run `finish`, or push manually: `git push origin <branch>:refs/heads/dev` |

The retained worktree is intentional: the commit, its tests and the manual
recovery commands all live there. Remove it only after the commit is on
`origin/dev` and `finish` has marked the item `in_review`.

**Runtime copy.** `~/.pi/agent/skills/` is installed by
`scripts/install_pi.sh`. The fixed behaviour reaches subsequent sessions
**only after** that script has refreshed the runtime skill copy, so re-run it
after pulling a change to `skill/implement/` (the `implement.py` it runs and
the skill text it reads).

Regression pins: `tests/test_implement_finish_local_dev_verified_sync.py`
(advance/refuse/restore/ancestry contracts), and
`tests/test_implement_finish_concurrent_orphan.py` (the end-to-end orphan
scenario).

### The main-checkout invariant these finish behaviours enforce

The normative statement — which main-checkout mutations are legitimate, which
are refused, and which code enforces each one — lives in
[worktree-isolation.md](worktree-isolation.md#the-main-checkout-is-a-guarded-surface),
together with the RCA and the recovery procedure. The three finish-side report
keys added for it are:

| Report key | Meaning |
|---|---|
| `report["steps"]["main_checkout_guard"]` | The main checkout (`repo_root`), snapshot time and baseline size, one verify entry per stage reached (`refactor`, `build_failure`, `gate_failure`, `user_abort`, `pre_push`, `pre_worktree_removal`) with its time, verdict, offending paths and actor evidence, the own-fast-forward churn allow-list and the final verdict |
| `report["steps"]["main_checkout_lock"]` | Lock path, whether it was acquired, when, how long the acquisition waited (`waited_seconds`), and the holder description when the finish was refused |
| `report["steps"]["full_suite_prelock"]` | The dev-push full-suite verdict resolved *before* the lock (SA-0MWFJS3820032YB4): the would-be-commit `tree` it is bound to, `verdict`, executed-vs-`cached`, `tooling`, `seconds`, and `lock_held` (always `false`); on a red verdict whose item commit is already published on `origin/<parent>`, `converged_published_commit` (`commit`, `source`, `target`, `origin_tip`) records the convergence (SA-0MXNMJ96N0018JV1) |
| `report["steps"]["local_dev_fast_forward"]` | Whether the pre-push advance ran (`advanced`), why it refused (`reason`), the pre-advance and remote tips, and the `own_churn` allow-list |
| `report["steps"]["local_dev_restore"]` | Whether a failed push restored local `dev` to `origin/dev`, and why not when it was skipped |
| `report["steps"]["push"]` | The dev push outcome, plus `gate_evidence` (`root`, `head`, `pushed`, `full_suite` classification) when the push succeeded (SA-0MVTFMB7K002Y1F3) |
| `report["steps"]["ancestry_assertion"]` | The resolved commit, target ref and remote tip verified after the push |
| `report["steps"]["status_readback"]` | Confirms the terminal `completed`/`in_review` transition actually stuck in the store |

Sibling behaviour outside this repository: the `wl` CLI (ContextHub) prints a
single actionable diagnostic instead of an `ERR_MODULE_NOT_FOUND` stack trace
when the shared build output (`packages/shared/dist`) is missing — see the
[ContextHub dev note](https://github.com/SorraTheOrc/ContextHub/blob/dev/docs/dev/wl-shared-dist-diagnostic.md).

## Per-child implementation lock (SA-0MVQ7VMRL00498YB)

`implement.py start` serialises the critical section of one work item — the
work-item claim plus worktree creation/resume — with a **per-work-item
exclusive lock**. `implement.py finish` takes the same lock for its own
critical section (see [Finish holds the per-child lock](#finish-holds-the-per-child-lock-sa-0mx4sk5l9009ywbs)). It exists because two concurrent `implement.py drive`
invocations could previously spawn two child sessions for the same child in the
same worktree: both wrote the same files, untracked work was replaced, and one
session's `finish` removed the worktree under the other
(SA-0MVOABYW00004978). The primitive lives in
`skill/shared/work_item_lock.py`; `phase_start` and `phase_finish` are the
choke points, so `drive`, `parent` and a manual `start`/`finish` all share it.

### Lock path and owner metadata

- **Path:** `<worklog>/locks/child-<work-item-id>.lock` — under the worklog
  **store**, never inside a worktree (a worktree can be removed mid-flight,
  while its lock must outlive it).
- **Store override:** `IMPLEMENT_CHILD_LOCK_DIR` replaces the resolved
  worklog store. It exists for **test isolation**: `phase_start` takes the
  real `flock` before its test-mocked steps and synthetic test ids share the
  repository's own prefix, so an un-isolated suite wrote — and raced — real
  lock files in the developer's `.worklog/locks`. The suites set it per test
  to a throwaway directory; it is unset in every production invocation (see
  [test isolation §9.8](test-isolation.md#98-per-work-item-lock-store-isolation-sa-0mvwj6u3j003tlrz)).
- **Mechanism:** a non-blocking exclusive advisory `fcntl.flock`
  (`LOCK_EX | LOCK_NB`) held for the holder's lifetime. There is no polling,
  no wall-clock TTL that can expire under a long legitimate session, and no
  waiting: a contender fails immediately.
- **Owner metadata** (JSON, written through the locked descriptor) records
  `agent`, `pid`, `session_id`, `started_at` (ISO-8601 UTC) and `token`.

### Acquire, refuse and fail closed

`phase_start` acquires the lock **before** claiming the item and before any
worktree creation/resume. A contender that does not acquire it reports
`action: "skipped-held"` and performs **no** store write: no claim, no
status/assignee mutation, no comment, no worktree create/remove, and no lock
metadata rewrite (the classification probe is read-only). The JSON report
carries:

| Field | Meaning |
|---|---|
| `action` | `"skipped-held"` |
| `success` | `false` |
| `held_by` | Holder metadata (`agent`, `pid`, `session_id`, `started_at`, `token`), or `null` when unreadable |
| `lock_path` | The lock file that is held |
| `message` | `Work item <id> is held by <agent>@pid <pid> (session <session>, since <started_at>). …` |

Ambiguity fails closed: an unreadable or corrupt lock file, or a failure to
record ownership, returns *held* (`acquired: false`) instead of overwriting a
possible live holder. The warning names the file so an operator can inspect it
and remove it only when no live holder exists.

`parent` and `drive` surface the same refusal — `action: "skipped-held"`,
`skipped_held: true`, `held_by`, `held_children`, and
`children[].held_by`/`children_processed[].held_by` — and spawn **no second
session** for the held child. `phase_parent` stops cleanly (no worktree
create/remove, no status mutation, no comment) and the parent/drive command
can be re-run once the holder finishes.

### Release semantics

The kernel owns the lock, not the bookkeeping:

- **Normal exit, early return, exception** — `phase_start` releases it in a
  `finally` around the whole mutating section.
- **`SIGINT` / `SIGTERM`** — the signal handler resets the item status and
  releases the lock deterministically before `os._exit`. If the signal lands
  after the claim but before the worktree exists, it also posts an explanatory
  comment on the work item (`Start phase interrupted by <SIGNAL> before the
  worktree was created…`) so a released item is never silently unexplained.
- **`SIGKILL` / crash** — guaranteed by the kernel when the descriptor is
  closed; no stale flock can survive a killed holder.

### Ownership token (`IMPLEMENT_CHILD_LOCK_TOKEN`)

Ownership is propagated by one explicit token, never inferred from pid
equality:

- The holder's token is exported as `IMPLEMENT_CHILD_LOCK_TOKEN` to every
  subprocess it spawns (`_invoke_implement`) and to the driven child session
  (`_child_session_env`).
- An acquire whose token matches the token in the lock file is a
  **re-entrant no-op** (`acquired: true`, `reentrant: true`): the driver's own
  `parent` → `start` chain and the driven child session (which runs
  `start`/`finish` for the same child id) are therefore never falsely blocked.
- A process with a different or absent token is a different owner, even if it
  happens to share the pid.

### Finish holds the per-child lock (SA-0MX4SK5L9009YWBS)

`phase_finish` acquires the **same** per-work-item lock (it is not a second
lock) after the worktree, placement and main-checkout snapshot resolution and
holds it for Steps 1-15 — the refactor, the build, the changed-scope gate, the
pre-lock full-suite verdict (`resolve_prelock_full_suite_verdict`), the
main-checkout lock, the commit, the push, the worktree removal and the
terminal write. It releases it on success, on every classified abort, on an
unexpected exception and on `SIGINT`/`SIGTERM`. This closes the 2026-11-20
incident (`RISE-0MWJHQYEI008ERIB`): a duplicate `finish` could previously
commit `30934b6` and launch an orphaned push while the first finish was still
resolving its pre-lock full-suite verdict, and the running finish then aborted
as `reason: infrastructure` although the commit existed.

- **Refusal is fail-closed and writes nothing.** A contender that does not
  acquire the lock returns `success: false`, `action: "skipped-held"`,
  `held_by` (the holder's `agent`/`pid`/`session_id`/`started_at`/`token`),
  `lock_path` and an actionable `message` naming the holder and the remedy.
  It runs no build, gate, pre-lock verdict, commit, push or comment, and it
  leaves the item in its prior state. The refusal fires **before** Step 1, so
  it also precedes the expensive pre-lock full-suite verdict.
- **Re-entrancy is token-based.** A driven child session and `parent`'s
  `_run_finish` subprocess inherit `IMPLEMENT_CHILD_LOCK_TOKEN`; their
  `finish` re-enters the holder chain's lock (`reentrant: true`) and is never
  refused. A different live owner is still refused.
- **Dead-pid reclamation is surfaced.** A lock whose recorded pid is dead is
  reclaimed at acquisition and reported in `steps.child_lock.reclaimed`
  (`agent`/`pid`/`session_id`/`started_at`; never the ownership `token`), with
  the reclamation logged and recorded in `warnings`/`reclaimed_from`.
- **Signal accuracy.** The phase records its progress (item, worktree,
  branch, empty commit) at entry, so a `SIGINT`/`SIGTERM` before the commit
  names a *finish* interruption — never the misleading
  `Start phase interrupted before the worktree was created…` comment the
  child lock alone would trigger for a finish.

`report["steps"]["child_lock"]` is emitted on every finish path (including a
refusal or an unexpected exception):

| Field | Meaning |
|---|---|
| `acquired` | `true` when this run owns the critical section (a real `flock` **or** a token re-entrant no-op), `false` on a refusal |
| `holder` | The owner metadata on success, the blocking holder's metadata on a refusal (the same shape as `held_by`) |
| `reentrant` | `true` when acquisition was a token-based re-entrant no-op |
| `reclaimed` | The reclaimed dead holder's `agent`/`pid`/`session_id`/`started_at`, or `null` |
| `path` | The lock file, `<worklog>/locks/child-<id>.lock` |
| `waited_seconds` | The measured non-blocking acquisition time (acquisition never waits; a live holder is refused, not waited out) |

**Lock ordering invariant: per-child lock first, main-checkout lock second —
never the reverse.** `phase_finish` acquires the per-child lock before Step 3c
acquires the main-checkout lock, and no code path may hold the main-checkout
lock while acquiring the per-child lock, so the two finish locks cannot
deadlock.

**Failure classification.** The refusal is recorded as the structured
`steps.child_lock` entry, so `classify_finish_failure` resolves
`(child_lock, lock_held)` to kind **`unknown`** — deliberately **never**
`infrastructure`. A duplicate finish is contention between live sessions, not
a host fault, and must never be retried on the drive infra budget that exists
for transient refusals. The regression pin is
`skill/implement/tests/test_finish_child_lock.py`.

### Driven sessions: the driver holds the child's lock (SA-0MW7LMUUQ00701KJ)

During a drive, the **long-lived `phase_drive` driver process is the lock
holder** — not the short-lived `start` subprocess inside `parent`. `parent`
runs `start` as a short-lived subprocess, so the lock that subprocess takes is
released before the driven session begins. Previously, while the session was
alive the lock file recorded a dead `start` pid and no kernel `flock` existed,
so the herdr hydrator (ContextHub, WL-0MVWDB3IG004NRIU) saw a pane-less item
whose claim holder looked dead and demoted it to `open` mid-implementation
(SA-0MVXWMVTH007MNJR).

- **Who holds it.** The driver itself. The lock file's recorded `pid` is the
  driver pid, and the kernel `flock` is held by the driver process.
- **For how long.** For the session's whole lifetime: from immediately before
  the session is spawned until the spawner returns (success, non-zero exit or
  timeout). Only the spawn is wrapped — the lock exists to cover the session
  itself.
- **How the token reaches the session.** The driver acquires the lock with
  `_new_child_lock(child_id)`, registers it as the process's held lock via
  `_set_child_lock`, and `_child_session_env()` then propagates
  `IMPLEMENT_CHILD_LOCK_TOKEN` to the spawned session (headless `pi -p` and
  the pane transport alike). The session's own `start`/`finish` re-enter the
  lock as a token-based re-entrant no-op; ownership stays token-based and is
  never inferred from pid equality.
- **Release paths.** The release sits in a `finally` around the spawn, so
  every spawner outcome releases it: success, non-zero exit and timeout all
  leave no stale `flock`, and the next `parent`/`start` acquires the lock
  cleanly (or reclaims a genuinely dead holder with the existing warning). An
  acquire that raises `OSError`/`RuntimeError` fails closed — the driver
  records `failed_child` and spawns nothing.
- **A different live holder is still refused.** If the lock is already held
  by a different live owner, the driver reports `action: "skipped-held"` with
  `held_by`, `held_children` and `lock_path`, and spawns no session for that
  child. A holder chain re-entering by this process's own token is reported
  as acquired (`reentrant`), never as contention. A reclaimed stale holder is
  surfaced in the drive report (`lock_reclaimed`, `reclaimed_from`,
  `warnings`).

**Residual window: driver death while the session lives.** If the driver is
killed while a spawned session is still working, the kernel releases the
driver's `flock` and the hydrator may demote the item mid-session — the
original symptom, narrowed from "every driven session" to "the driver died
before its session finished". This is an **accepted residual window**: the
session itself keeps running (its `start`/`finish` still re-enter by token and
its work completes). **Option B** — the spawned session itself holding the
lock for its own lifetime — would close the window, but it needs a dedicated
lock-holder process that outlives the driver's spawn call, so it is
deliberately out of scope here.

### Stale-holder reclamation

A recorded owner whose pid is no longer alive does not block forever. When the
kernel lock is free but the file still records a dead pid, `acquire()` reclaims
it and logs:

```
reclaimed stale work item lock <path>: previous holder <agent> (pid <pid>) is no longer alive; kernel lock was free.
```

The `LockResult.reclaimed` field carries the previous holder's metadata and
`phase_start` logs the reclamation **and surfaces it in the report**, naming
the previous holder (SA-0MVUX6Q4S006KII3 — the parent epic's AC3 requires the
reclamation to be visible to a `--json` consumer, not only in the log). A
`SIGKILL`ed holder needs no manual cleanup: killing the process releases the
flock, and the next acquire reclaims the stale metadata.

Report fields recorded when a stale lock is reclaimed:

| Field | Meaning |
|---|---|
| `lock_reclaimed` | `true` when this acquire reclaimed a dead holder's lock (absent or `false` otherwise — never a phantom `true`) |
| `reclaimed_from` | The reclaimed holder's `agent`, `pid`, `session_id` and `started_at` (the ownership `token` is deliberately **not** copied into a report) |
| `lock_path` | The lock file that was taken over, `<worklog>/locks/child-<id>.lock` |
| `warnings` | Human-readable line(s) naming the reclaimed holder, e.g. `Reclaimed a stale per-child lock for <id> from <agent>@pid <pid> (session <session>, since <started_at>); the recorded holder pid is dead, so the lock was taken over (the previous session crashed).` |

`parent` and `drive` forward a child's reclamation into their own reports, so a
drive-level consumer sees it without reading the child's log:
`lock_reclaimed`, `reclaimed_from`, `lock_path`, the child id in
`reclaimed_children`, the same `warnings` entry, and a `message` that names the
reclaimed child. A clean acquire never emits any of these fields.

### Diagnosing a held child

When `start`, `parent` or `drive` reports `skipped-held`:

1. **Read the lock file.** `cat <worklog>/locks/child-<id>.lock` gives the
   holder's `agent`, `pid`, `session_id`, `started_at` and `token`. The
   report's `held_by` (plus `lock_path` in a `start` report) exposes the same
   values without opening the store.
2. **Confirm the holder is alive.** `ps -p <pid> -o pid,lstart,cmd` (or
   `kill -0 <pid>`). A live pid means an in-flight session owns the child: let
   it finish and re-run the parent/drive command; never start a second writer.
3. **When reclamation happens automatically.** Only when the recorded pid is
   provably dead (`ProcessLookupError`) *and* the kernel lock is free — the next
   acquire reclaims and warns, and surfaces the reclaimed holder in the report
   (`lock_reclaimed`, `reclaimed_from`, `warnings`). A pid owned by another user
   (`PermissionError`) or an ambiguous `OSError` is treated as alive (fail
   closed), so it is never stolen.
4. **Corrupt metadata** is never auto-reclaimed: the warning names the file.
   Inspect it, confirm no live holder exists, and only then remove it.

### Scheduling hold versus live process lock

Keep the two holds distinct — they answer different questions and neither
substitutes for the other:

| Signal | Where it lives | Meaning |
|---|---|---|
| `child-<id>.lock` + `IMPLEMENT_CHILD_LOCK_TOKEN` | Worklog `locks/` directory, held by a live process | **Live process lock**: a session is executing the child's critical section right now; no second writer is admitted. |
| `--assignee <agent>` on the work item | Worklog item metadata | **Human-visible scheduling hold**: a producer/agent has reserved the item; it is a coordination convention, not proof of a running process, and a stale assignee does not block `phase_start`. |

A child can be held by a live process while its item shows no assignee (the
claim is status-only), and an assigned item can have no live lock (the holder
exited). Reports surface the lock's `held_by`; they never infer a live holder
from `assignee`.

### Scope limits and tests

- One lock per **child work item**; serialising whole `drive` invocations (a
  driver-level mutex) is explicitly out of scope.
- The lock does not nest into the host-wide `process_semaphore` slot pools.
- Regression pins: `skill/shared/tests/test_work_item_lock.py`
  (acquire/release, token re-entrancy, SIGTERM release, dead-pid reclamation
  with warning), `skill/implement/tests/test_phase_start_child_lock.py`
  (`phase_start` ordering/refusal/signal/token propagation, `skipped-held`
  reports) and `skill/implement/tests/test_drive_child_lock.py` (two concurrent
  subprocesses: exactly one acquires, the loser writes nothing and the winner's
  files are not diverged). Lock-store isolation is pinned by
  `skill/implement/tests/test_phase_start_claim.py::test_child_lock_lives_in_the_isolated_store_not_the_real_one`
  and `tests/test_implement_child_lock_isolation.py`. The driven-session
  holder documented above is pinned by
  `tests/test_implement_driven_lock_holder_doc.py`.

## Herdr session boundary helper and fake CLI (SA-0MVPHXNTJ006TNFB)

`skill/shared/herdr_session.py` is the single, injectable boundary the
pane-driven `drive` transport builds on. `herdr_pane.py`
(SA-0MTFLQEQQ0083EW1) owns *pane titles*; this helper owns the **session**
surface an epic child needs — split a sibling pane, start an interactive agent
in it, prompt it, wait for its lifecycle state, then close or rename the pane.
It reuses `herdr_pane`'s `HERDR_BIN_PATH` resolution and subprocess-env
handling (`resolve_herdr_bin`, `subprocess_env`) rather than duplicating them,
and follows the same fail-open style.

### Surface

One client, `HerdrSessionClient`, whose every method returns a parsed result
dict or a fail-open `{"success": False, "reason": ...}` — **it never raises**:

| Method | herdr call |
|---|---|
| `split_pane(cwd, direction="right", env=None, focus=False, current=True, pane_id=None)` | `pane split --current --direction <dir> --cwd <path> [--env K=V]… --no-focus` |
| `start_agent(name, pane_id, kind="pi", args=[...], timeout_ms=None, ready_budget_seconds=0.0)` | `agent start <name> --kind pi --pane <id> -- <args>` |
| `prompt_agent(target, text, wait=True, until=None, timeout_ms=None)` | `agent prompt <target> <text> --wait [--until <state>]… [--timeout <ms>]` |
| `wait_agent(target, until=None, timeout_ms=None)` | `agent wait <target> [--until <state>]… [--timeout <ms>]` |
| `close_pane(pane_id)` | `pane close <pane_id>` |
| `rename_pane(pane_id, label)` | `pane rename <pane_id> <label>` |

Success results carry `pane_id`, `agent`, `agent_name` and `agent_status`
parsed defensively from `.result.pane.pane_id` / `.result.agent`. An unexpected
payload is reported as a failure (`unexpected herdr response (expected …)`)
instead of being assumed — Herdr API drift is a recorded risk, so an unknown
shape must stop the chain cleanly, never crash it. Failures carry the herdr
error `code` (e.g. `agent_not_ready`, `agent_blocked`, `timeout`,
`pane_not_found`), the exact `command` and the `returncode`.

`pane split` never creates a tab or workspace: it splits the calling pane
(`--current`) so each child appears as a sibling pane in the caller's tab.

### Agent naming

herdr names must match `[a-z][a-z0-9_-]{0,31}` and be unique among live agents.
`agent_name_for_child(child_id, existing=…)` derives
`drive-<child-id-lowercased>`, collapses unsafe characters to `-`, truncates
deterministically to 32 characters, and appends `-2`, `-3`, … when the result
collides with a name already in use (staying inside the same length budget).
`start_agent` refuses an invalid name with a reported reason before invoking
herdr, so a malformed name can never reach the CLI.

### `agent_not_ready`

`herdr agent start` requires the pane to be at its interactive shell prompt.
When it is not, herdr returns `agent_not_ready`; `start_agent` retries within
`ready_budget_seconds` (polling every `poll_interval`, both injectable clocks)
and otherwise surfaces the code as a reported reason with `attempts`. A
non-readiness error is never retried.

### Fake CLI (test-only)

`skill/shared/tests/fake_herdr_cli.py` provides both flavours of the double:

- **`FakeHerdrRunner`** — an in-process `subprocess.run` replacement with
  ordered scripted responses, recording every argv.
- **the executable shim itself** — run the module as a script for a real
  subprocess boundary; it records each invocation as one JSON line
  (`{"argv": [...]}`) to `FAKE_HERDR_RECORD` and prints the next response from
  `FAKE_HERDR_SCRIPT` (`--script`/`--record` flags override the env vars).

Responses are consumed in order, so a script pins the call order while the
record file proves the exact arguments the caller built. Response builders
(`pane_info_response`, `agent_started_response`, `agent_prompted_response`,
`agent_info_response`, `ok_response`, `error_response`) emit the real CLI's
envelopes (verified against `herdr` 0.9.5), including `done`, `blocked`,
`timeout`, `agent_not_ready` and CLI-failure transitions — no live Herdr is
needed by any test.

### Tests

`skill/shared/tests/test_herdr_session.py` covers naming (valid, truncated,
collision), the exact argv of every call, the absence of tab/workspace
creation, the `done`/`blocked`/`timeout`/`unknown` transitions, the
`agent_not_ready` retry and exhaustion paths, every fail-open mode, and an
end-to-end shim run asserting a full split → start → prompt → wait → close
sequence.

## Pane-driven drive transport and opt-in (SA-0MVPHYIIE002OBC8)

`implement.py drive <parent>` can run each child's implementation session as an
**interactive Pi TUI agent in a sibling Herdr pane** of the calling tab instead
of a headless `pi -p` subprocess. The transport is chosen per invocation and
the headless path remains the default everywhere else.

### Selection (fail-open)

Pane driving is selected only when **both** halves agree:

| Condition | Source |
|---|---|
| Herdr is present | `HERDR_ENV=1` **and** a resolvable herdr binary (`HERDR_BIN_PATH`, else `herdr` on `PATH` — the same resolver `herdr_pane` uses for pane titles) |
| The operator opted in | `--pane-sessions`, or `IMPLEMENT_DRIVE_PANE_SESSIONS=1` |

`--no-pane-sessions` is an explicit opt-out and wins over an ambient
`IMPLEMENT_DRIVE_PANE_SESSIONS=1`. Any other combination — not inside Herdr, no
binary, no opt-in — returns the existing `_default_session_spawner` unchanged,
so the downtime worker, audit dispatch and CI keep the headless path even if a
stray flag is passed. `spawn_session` remains the test injection point;
`_select_session_spawner(pane_sessions, focus, env, default, client)` is the
production selector.

### `_pane_session_spawner`

`_pane_session_spawner(child_id, worktree_path, timeout, env, verbose=False,
*, focus=False, client=None, model=None, child_title=None)` mirrors the headless
spawner's contract and adds `pane_id` and `transport`:

1. `pane split --current --direction right --cwd <worktree> --env K=V … --no-focus`
   — a sibling pane in the caller's tab (never `tab create` / `workspace
   create`).
2. `pane rename <pane_id> "Implement <child title> - <child id>"` — names the
   pane the instant it exists, before the agent starts (see [Naming on
   creation](#naming-on-creation-sa-0mwuvmyu40071coy)). Herdr 0.9.5's `pane split` has no
   naming flag, so the label is applied with a follow-up rename; the child
   title is threaded from `phase_drive`'s `wl show --children` records and a
   blank title falls back to `Implement - <child id>`.
3. `agent start drive-<child-id> --kind pi --pane <id> -- --provider
   <provider> --model <model> --approve --no-extensions` — the same
   extensions-disabled child session shape as the headless path, carrying the
   same pre-resolved model pair in the same argv position
   (`_provider_model_argv`); `agent_not_ready` is retried within a 30 s
   readiness budget.
4. `agent prompt <name> "/skill:implement <child>" --wait --until done --until
   blocked --timeout <child budget>` — the interactive turn that runs the leaf
   workflow. Completion is still decided by the next `phase_parent` stage
   re-read; the prompt wait only occupies the session like the headless
   process would.

The result is `{"success", "returncode", "reason", "pane_id", "transport"}` — a
superset of `_default_session_spawner`'s shape, so `phase_drive`'s existing
success/failure handling, `completed-late` reconciliation and stranded-child
detection are reused unchanged. The one addition is the pane lifecycle: the
driver closes or retains the pane it created (see below). Every herdr call is
fail-open: a split, start or prompt failure is a reported `reason` (with the
herdr error code), never an exception, and the chain stops cleanly. A prompt
timeout is worded as `… timed out after Ns: …` so `_reconcile_spawn_failure`
still classifies it as a bound rather than a verdict.

### Naming on creation (SA-0MWUVMYU40071COY)

A drive-created child pane is **named on creation**, so the operator can tell
which child it is working on the moment it appears without reading scrollback.
The label is composed by
`shared.herdr_pane.compose_drive_pane_label`:

```
Implement <child title> - <child id>      # e.g. Implement Fix pane naming - SA-0MW54FB49007Q7OT
Implement - <child id>                    # when no title is available
```

- **60-unit bound.** The label is bounded by Herdr's 60 UTF-16-unit pane-title
  limit. When it would overflow, the descriptive part is truncated with `…`
  and the trailing ` - <child id>` suffix is **preserved**.
- **Id-suffix contract.** ContextHub's pane reaper
  (`paneItemIdFromLabel`) parses that trailing ` - <work-item-id>` to look up
  `needsProducerReview`. Without it the item id is empty and the flag defaults
  to false, making a review-pending pane eligible for automatic closure. The
  suffix is therefore never truncated away.
- **Fail-open.** Naming is advisory: a `pane rename` failure is logged and
  recorded on the spawn result (`pane_label_updated: false`, plus the herdr
  `reason`) and the drive continues — split → rename → agent start → prompt is
  never aborted by a naming failure.
- **Verdict composition.** The later done/blocked/retained verdict rename
  prepends `✅`/`⚠️`/`🚫` to this base label via
  `herdr_pane.compose_pane_title`. Prefixes never stack and the id suffix is
  preserved through the verdict rename.

### Pane lifecycle and report parity (SA-0MVPHZ1CI0045QR0)

The **agent's settled session state is a fast-path signal, never the verdict**.
Completion of a child is decided by the next `phase_parent` stage re-read
(`children_processed`), exactly as the deferred worktree removal is. The pane
is disposed of by that signal:

| Session outcome | Pane | Reported |
|---|---|---|
| `done` and the parent confirms a terminal stage | **closed** (`pane close <id>`) | entry `pane_closed: true`, `pane_cleanup` |
| `done` but the parent still sees the child non-terminal | **retained** | `retained_panes` entry, ⚠️ title |
| `blocked` (agent needs a human decision) | **left open** (deliberately, for inspection), chain stops | `blocked_child`, `blocked_pane`, `retained_panes`, 🚫 title |
| timeout | **closed** (after reconciliation), chain stops | entry `timed_out: true`, `pane_closed: true` |
| timeout whose child is already terminal | **closed** | `completed-late`, `pane_closed: true` |
| other failure, child not terminal | **retained** as evidence | `retained_panes`, ⚠️ title |
| drive ended before the parent reported the child | **retained** (reported, no title) | `retained_panes` |

`blocked` is a distinct verdict (`children_driven[].result == "blocked"`,
rendered 🚫): the drive does **not** re-spawn the child (it would immediately
block again) and does **not** close its pane. `blocked_child` / `blocked_pane`
name it, an actionable `herdr pane read <pane_id>` remedy is reported, and a
comment is posted on the child. A retained pane is titled through
`herdr_pane.update_pane_title(verdict, pane_id=…)` — `attention` (🚫) for a
blocked child, `note` (⚠️) for a failed one — so the pane grid shows the
verdict without opening the child's log. Titles are fail-open and never break
the chain, and no title is applied when the drive has no verdict yet.

**Report parity.** Both outputs keep their existing shape and gain additive
keys:

- every `children_driven` entry carries `transport` (`pane`/`headless`) and
  `pane_id` (`None` on the headless path);
- `pane_closed` / `pane_cleanup` record a close outcome;
- `retained_panes` lists `{id, pane_id, verdict, reason, remedy}` for every
  pane kept open;
- `blocked_child` / `blocked_pane` record the blocked stop.

The human rendering prints a `transport: pane, pane <id>` line per driven
child and a **"Panes retained for inspection"** list with the inspection
remedy, so an operator running `drive` in a terminal sees the same facts a
`--json` consumer does.

### Environment isolation

The pane child receives the environment built by `_child_session_env`:
`IMPLEMENT_DRIVE_ACTIVE=1`, `IMPLEMENT_WORKTREE_PATH`, `WL_WORKLOG_DIR` (the
child's resolved owning store — see
[worktree-isolation](worktree-isolation.md#store-resolution-for-a-driven-child))
and — when present — the per-child lock token. `HERDR_LOCAL_PREFERENCE` is
also on the allow-list (`PANE_CHILD_ENV_KEYS`), so a local-preferred driving
pane forwards its preference to the pane child and the allow-list extension
sends the header (see *Headless-safe extension allow-list and local
preference*). Only those markers are
forwarded through `pane split
--env` (an allow-list: the whole inherited environment never enters the
recorded argv, so secrets cannot leak there). `PI_SESSION_ID` and
`PI_SESSION_FILE` are removed by `_child_session_env` and never re-injected.
Because `herdr agent start` has no unset-environment option, the same scrubbed
environment is handed to the herdr CLI process itself — the `env -u
PI_SESSION_ID -u PI_SESSION_FILE` equivalent — so the launched TUI cannot
inherit the driving session's identity from this process either.

`WL_WORKLOG_DIR` is session-scoped: the driven child keeps the pointer for its
own `wl` store resolution, but the test subprocesses its dev-push full-suite
gate spawns do **not** inherit it. `wl` honours the pointer over cwd-based
discovery, so the inherited value would redirect fresh-repo/temp-project
fixtures (e.g. `skill/intake/tests/test_intake_fresh_repo_e2e.py`) at the host
project's store and false-red the gate (~8 failures, SA-0MXPLVKQA000GLNA).
The runner's `subprocess_env_with_scrubbed_overrides()` (behind
`_suite_command_env()`) therefore scrubs `WL_WORKLOG_DIR` through
`shared.store_pointer_env.scrub_store_pointers()` — the scrub touches only the
test subprocess environment; the child session's own environment keeps the
variable.

### Focus

`--focus` / `--no-focus` control whether each new child pane takes focus. The
default is **`--no-focus`** so driving an epic never moves the operator's focus
away from the session they invoked it from; the exact flag passed to `pane
split` is asserted in the tests.

### Worked example: driving an epic in a Herdr tab

An operator in a Pi session running inside a Herdr pane drives a three-child
epic:

```bash
python3 $(skill_path implement)/scripts/implement.py drive SA-0MVLKHY27005UK40 --pane-sessions
```

**What the operator sees.** A sibling pane appears to the **right** of the
calling pane for each driven child — `pane split --current`, never a new tab or
workspace — running an interactive Pi TUI agent named `drive-<child-id>` with
`/skill:implement <child-id>` as its prompt. Focus stays in the invoking pane
(the default is `--no-focus`). The invoking pane prints, as the chain advances:

```text
  ✅ SA-…C1 (attempt 1): finished
     transport: pane, pane w1:p7
...
  Panes retained for inspection: 1
     SA-…C2: pane w1:p9 (attention) — the driven agent reported `blocked`; a human decision is needed
       inspect with: herdr pane read w1:p9
```

Each child's pane is closed once the next `phase_parent` re-read confirms that
child reached a terminal stage, so a green chain leaves no panes behind.

**A blocked child.** When a child agent settles `blocked` — it needs a person to
answer something — the drive stops rather than re-spawning a session that would
block again. `--json` reports `blocked_child` and `blocked_pane`; the human
output lists the pane under **Panes retained for inspection** with its remedy.
The pane is **deliberately left open** and titled 🚫, so the operator can see
which pane to look at without guessing. Read it with the printed remedy:

```bash
herdr pane read w1:p9
```

and a comment on the child work item records the same instruction.

**Resuming after intervening.** Answer the question in the blocked pane, or
resolve the blocker outside it (a `wl` update, a missing decision on the child
the agent asked about), then re-run the **same** command:

```bash
python3 $(skill_path implement)/scripts/implement.py drive SA-0MVLKHY27005UK40 --pane-sessions
```

`phase_parent` skips children that are already terminal and takes up the first
child that still has work. A pane session that is still alive holds that
child's per-child lock, so the re-run reports the child as `skipped-held`,
names the holder (`agent`, `pid`, `session_id`, `started_at`) and spawns
nothing — finish or close that pane session first instead of racing it. Panes
retained by an earlier `drive` invocation are not tracked by the new one, so
close any you no longer need (they are listed in the earlier report).

**Without Herdr, or from an automated caller.** The same command run outside
Herdr (no `HERDR_ENV=1`, no resolvable binary), without `--pane-sessions`, or
with `--no-pane-sessions` uses the headless `pi -p` spawner unchanged and
reports `transport: headless` with `pane_id: null`. The downtime worker, audit
dispatch and CI therefore keep the headless path even if a stray flag is
passed.

### Tests

`skill/implement/tests/test_drive_child_session.py` covers the spawner's exact
herdr argv (split → start → prompt, no tab/workspace creation), the
`--focus`/`--no-focus` flag, the env allow-list and the `env -u` equivalent,
fail-open split/start/prompt failures (including a prompt timeout), the
detection × opt-in selection matrix, and end-to-end `phase_drive` runs through
the pane transport with a fake herdr CLI — including the pane lifecycle
(closed on a terminal child, left open and reported on `blocked`).
`tests/test_implement_drive.py` (`TestDrivePaneLifecycle`) pins the
done/blocked/timeout/completed-late and failed-close outcomes, the close
happening only after the terminal stage is confirmed, and the human report's
retained-pane rendering. No live Herdr is needed.

---

## Appendix — relocated SKILL.md prose (SA-0MVYDCUWA001Z8K0)

`skill/implement/SKILL.md` was restored to its operational brief size class
(≤20,000 B) by relocating the deep reference prose below **verbatim** into
this appendix (AC2 of SA-0MVYDCUWA001Z8K0). Workflow semantics are
unchanged; the brief keeps the operational step sequence and links here for
rationale, tables, guard matrices, failure-mode taxonomies and SA-tagged
feature cards. Relative links are rewritten for this document's location.

### Relocated: StatusLifecycle Integration

## StatusLifecycle Integration

Status transitions are managed by the shared `StatusLifecycle` context manager
from `../shared/status_lifecycle.py`. The orchestration script (`implement.py`)
uses it automatically: `phase_start()` claims (`in_progress`); `phase_finish()`
wraps build/test/commit/push in `with StatusLifecycle(..., target_stage="in_review")`
(success → `completed`/`in_review`; error → original status restored);
`phase_abort()` resets to `open` (also `implement.py abort <WIP-id>`). Manual
use: `StatusLifecycle.update_status()` or the context-manager pattern in
`../shared/status_lifecycle.py`.

**Assignee release on every terminal outcome.** Each implement run releases
the assignee when it ends, regardless of how it ends, per the
[assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)
(canonical wording; cross-referenced here rather than restated):

- successful `finish` clears the assignee together with the
  `completed`/`in_review` transition: the context manager is built with the
  agent's `assignee=`, and `StatusLifecycle` releases the claim it holds on
  every exit path by default (`preserve_assignee_on_exit=True` is the only
  documented opt-out — its legitimate uses and the inline-comment
  requirement are documented with the invariant)
- every failure/abort reset to `open` (`phase_start`, `phase_finish`,
  `phase_abort`, the signal/KeyboardInterrupt safety reset) also passes
  `assignee=""`
- epic/parent completion and the stranded-child `drive --finalise` path
  clear the assignee on the `completed`/`in_review` advance

A finished or released item is therefore never left on a scheduling hold.

**Invariant (SA-0MTFTFUIH000UWM9): actively worked => `in_progress`.** No
`wl` mutation (description/comment/child creation) while `status: open`. Guard
with `StatusLifecycle.require_claimed(<id>)` before any mutation; on any
in-session resume, re-claim first via `StatusLifecycle.ensure_claimed(<id>)`
(idempotent).

**Terminal status on both finish paths (OSL-0MVME1PI5005WU58).** `finish`
persists `completed`/`in_review` on the push-with-diff path **and** on the
no-op-push path (a branch with no diff from `origin/dev` — e.g. a
verification-only item): both paths reach the same
`with StatusLifecycle(..., target_stage="in_review")` exit, so the terminal
write is issued either way. After that write, `finish` reads the item back
from the main-checkout store (`_assert_terminal_status`) and **fails loudly**
— item released to `open`, non-zero result — when the store does not hold
`completed`/`in_review`, so a silently lost lifecycle write can never be
reported as success. The read-back runs only after a confirmed successful
push; a failed push, build, or gate still leaves the item `open`. Regression
pin: `tests/test_finish_no_diff_status.py`. Deliberate gap: the read-back
*reports* a lost write, it does not repair it — re-run `finish` after
investigating the store.

### Relocated: Project-local extensions

## Project-local extensions

The implement skill consumes the project-local extension convention
(`.pi/skills_extensions/implement/`, contract SA-0MSQ7MQEJ0064ZB0):

- **`SKILL_PREFIX.md`** is surfaced by `implement.py start` after the gating
  steps and before the first actionable step; `SKILL_POSTFIX.md` is surfaced
  by `implement.py finish` after the final step. Both are recorded in the JSON
  report (`extension.prefix_prose` / `extension.postfix_prose`).
- **`extension.json`** may declare `ignoreDirtyPaths` — a list (or single
  string) of repository-relative path prefixes that are *expected* to be dirty
  and therefore do **not** hard-fail the dirty-tree gate or the worktree
  placement gate, e.g. `{"ignoreDirtyPaths": [".llm-wiki/"]}`.

The declaration is project-scoped, explicit and additive: it can only relax
`git_has_dirty_files()` for the named prefixes, never for the rest of the
checkout, and never for the `.worklog/` or build → test → commit gates.
Absence is a no-op (byte-for-byte unchanged behaviour). A malformed extension
is a loud failure: `implement.py start` refuses with an actionable message and
releases the work item (status → `open`). Uncommitted expected-dirty paths are
never stashed, committed or reverted. See
[docs/dev/skill-extensions.md](../../docs/dev/skill-extensions.md).

### Relocated: Background Job Etiquette

## Background Job Etiquette

The canonical guidance for running and waiting on long-running background
processes lives in the shared doc
[`../shared/background-job-etiquette.md`](../../skill/shared/background-job-etiquette.md)
(SA-0MVCX570P003VLBK), which this section mirrors and must stay consistent
with (SA-0MVDP5JTK009HWOT AC4).

When a step needs to run a long-running background process (audit, build,
release, batch job), follow this pattern:

**launch → prepare other work → one completion-driven wait with progress → collect result**

1. **Launch** the job with a redirect to a tailable log, e.g.
   `nohup python3 ... > /tmp/job.log 2>&1 &`; record the PID and log path.
2. **Prepare other work** while it runs — read context, draft docs, update
   the work item. Do **not** idle-sleep.
3. **Wait once, completion-aware**, with the shared helper
   `../shared/wait_for_job.py` (SA-0MVCX570P003VLBK):

   ```bash
   python3 ../shared/wait_for_job.py --pid $PID \
     --log /tmp/job.log --pattern "Audit complete" \
     --timeout 3600 --interval 60 --message "audit SA-XXXX"
   ```

   It polls at the configured interval (default ≤ 60 s), emits a timestamped
   heartbeat at least once per poll interval (tailable in a herdr pane), and
   returns **as soon as** the job's completion marker appears (process exit /
   checkpoint ``--marker`` / ``--log``+``--pattern``), never after a fixed
   sleep. ``--log`` without a paired ``--pattern`` only tails output and needs
   ``--pid`` or ``--marker`` for completion; a bare ``--log`` is a usage error.
   With ``HERDR_SOCKET_PATH``/``HERDR_PANE_ID`` set it reports
   ``working``/``blocked`` to the herdr sidebar (silently optional). A
   ``herdr_status`` startup line shows whether sidebar reporting is enabled
   (and for which pane), so an operator can see at a glance why a sidebar is
   (not) updating. On completion the final line is followed by a terminal
   bell; set ``WAIT_NOTIFY=1`` (with ``notify-send`` on PATH) for a desktop
   notification (fail-soft, disabled by default).
4. **Collect** the result from the log / exit code and continue.

**Feedback channels** (which interface shows what):

- **Live job output (on by default):** the helper tails the job's output and
  prints only the lines written since the previous poll (last 10,
  `--tail-lines N`). The source is an explicit `--log FILE`, otherwise for a
  `--pid` wait the file that process' stdout/stderr is redirected to
  (`/proc/<pid>/fd/1`). `--no-tail` disables it.
- **Process vitals:** every poll emits `progress: elapsed … state=… cpu=…
  rss=… threads=… children=…`, so a wait whose output is unreadable (pipe or
  socket) still shows liveness.
- **Interactive pi TUI:** the bash tool streams this partial output live into
  the tool box (live elapsed timer; Tab expands beyond the last 5 lines).
- **Herdr sidebar:** with ``HERDR_SOCKET_PATH`` + ``HERDR_PANE_ID`` exported
  into the wait process, the helper sends ``pane.report_agent``
  (``working``/``blocked`` + message) every poll interval; without them it
  silently degrades — check the ``herdr_status`` startup line to confirm.
- **Completion:** terminal bell in text mode; ``notify-send`` desktop
  notification when ``WAIT_NOTIFY=1`` and the binary is present.

> **Make the job's output visible.** Redirect job output to a file and run it
> unbuffered, otherwise the tail stays silent until the process flushes:
>
> ```bash
> nohup python3 -u my_job.py > /tmp/job.log 2>&1 &
> python3 ../shared/wait_for_job.py --pid $! --timeout 3600 --interval 60 \
>   --message "audit SA-XXXX"
> ```
>
> Any other program works too (`stdbuf -oL <cmd>`); when a tail stays silent the
> helper says so explicitly and suggests the fix.

> **Deprecated:** fixed-length ``sleep N`` polling of background processes
> (`sleep 900; grep <log>; ps aux | grep` loops) is deprecated. A 23.7 h
> session spent 88.6% of its time sleeping (95 ``sleep`` calls totalling
> 21.0 h); each wake-up costs a full model round-trip and nearly always
> returns "no change". Use the completion-driven wait above instead.

### Relocated: Test Timeout Configuration

## Test Timeout Configuration

The finish step's changed-scope validation runs through `implement.py finish` with a
per-command timeout (default **600 seconds**). Repos with slow test suites can
override this via `.pi/test-config.json`:

```json
{"timeoutPerCommand": 1500}
```

The `timeoutPerCommand` field is read from `.pi/test-config.json` in the project
root. When the file is absent, the field is missing, or the value is invalid,
the default of 600 seconds is used. This keeps other repos unaffected — only
projects that explicitly create the file get the override.

Set the value high enough to cover the full suite with headroom (e.g. TCE uses
1500 to cover its ~19-minute suite).

### Relocated: Push Timeout (SA-0MUH9R74O002MQDU)

### Push Timeout (SA-0MUH9R74O002MQDU)

The push step (git push to `dev`) also uses `_resolve_test_timeout()` to
resolve its timeout from `timeoutPerCommand` in `.pi/test-config.json`, defaulting
to 600 s when the config is absent.  The old hard-coded 120 s timeout is removed.

When the push times out (typically because the pre-push hook is still running the
full test suite):

- The entire process group is killed via `os.killpg()` so orphaned
  `run_tests.py` children cannot survive and deadlock subsequent pushes.
- A `PushTimeoutError` is raised carrying the commit hash, branch name, and
  timeout value.
- `phase_finish` catches this and posts a manual-push comment on the work item
  (commit hash + branch + `git push origin` instruction).
- The work item status is reset to `open` (not silently abandoned).

Recovery: push manually from the worktree that holds the pushed commit
(never the main checkout, or the gate could measure a different tree):

```bash
git push origin <branch>:refs/heads/dev
```

### Relocated: Dev-push gate reason and transport retry (SA-0MVSJX5HS002DJHI)

### Dev-push gate reason and transport retry (SA-0MVSJX5HS002DJHI)

The dev push used to report `git push to dev failed` for every non-zero exit,
so an agent could not tell *fix the code* from *retry later*.

- **The hook names its reason.** `.githooks/pre-push` consumes the runner's
  `--json` aggregate and prints a stable `gate_reason=<code>` line plus a
  distinct diagnostic: `slot_contention`, `timeout`, `killed`, `unparsed`,
  `test_failure`, `infrastructure` or `unknown`. `finish` parses the line and
  records `report["steps"]["push"]["reason"]` and posts the reason with its
  remedy on the work item, instead of the generic failure. The red-suite
  `test_failure` message is unchanged in substance.
- **The pushed-commit guard is distinguishable.** §3a of `.githooks/pre-push`
  refuses a dev/main push *before* the suite runs when the gate tree is not the
  pushed commit (or is dirty at it), so it prints no `gate_reason=` line.
  `finish` recognises the guard's stable diagnostic and reports the distinct
  reason `refused_by_pushed_commit_guard`, with the pushed sha, gate HEAD and
  gate tree in `report["steps"]["push"]["refused_by_pushed_commit_guard"]`;
  the remedy names the worktree push. The normal path already pushes from the
  worktree that holds the commit, so this is a fail-closed safety net.
- **The fast-forward is retried after the recovery rebase.** When Step 5's
  local-dev fast-forward was refused (`local_dev_diverged` /
  `commit_not_based_on_remote_tip`) because a sibling moved `dev`, the
  non-fast-forward recovery rebases onto `origin/dev` and then retries the
  fast-forward for the rebased commit
  (`report["steps"]["local_dev_fast_forward"]["retry"]`), so the main
  checkout's `dev` tracks the pushed commit. A second refusal is recorded and
  never fails the finish.
- **Transient transport closes and auth/connect failures retry.**
  `Connection … closed by remote host`, `Connection reset by peer`, `remote
  end hung up unexpectedly` and `kex_exchange_identification` are retried up
  to 3 attempts with jittered exponential backoff from the **same cwd**, so
  the gate re-runs and serves its cached full-suite entry. AC1
  (SA-0MW22SEMV00230O5) extends the retryable set to the concurrent-run
  auth/transport signatures (`Permission denied (publickey)`, `Could not
  read from remote repository`, connect timeouts/resets, a remote `Internal
  Server Error`), reported on exhaustion as `reason: transport`
  (infrastructure). Branch-policy and non-fast-forward errors are never
  retried as transport (non-fast-forward keeps its dedicated rebase
  recovery), and a timeout still raises `PushTimeoutError` immediately.
- **SSH keepalives keep the idle gate connection alive** (SA-0MVWNHLQQ002TFZR).
  The pre-push full suite runs *after* git opens the SSH connection and
  produces no SSH traffic, so a remote that closes idle connections (GitHub)
  drops it before the ref update and silently discards a green gate.
  `git_push_to_dev()` therefore sets `GIT_SSH_COMMAND` in the push child env to
  an ssh invocation carrying `-o ServerAliveInterval=30 -o
  ServerAliveCountMax=20 -o TCPKeepAlive=yes`, preserving any operator
  `GIT_SSH_COMMAND` (an existing `ssh …` command is merged; one that already
  sets `ServerAliveInterval` is left untouched). The fix travels with a fresh
  clone/worktree — no per-operator `~/.ssh/config` edit.
- **A lost ref update is a distinct, loud failure.** If the retries are
  exhausted on a transport close, the push raises `PushTransportLostError` and
  `finish` records `reason: connection_closed` (infrastructure) with a
  "transport lost — not a test failure" comment, never "full suite green"
  followed by silence. This is distinct from a red suite
  (`gate_reason=test_failure`).
- **Fairness, not capacity.** `process_semaphore`'s arrival-ordered turnstile
  grants a free slot to the lowest outstanding ticket, so a waiter is bounded
  by its queue position instead of being overtaken indefinitely;
  `TEST_MAX_CONCURRENCY` is unchanged. See
  [docs/dev/test-skill-reference.md](../../docs/dev/test-skill-reference.md).

### Relocated: Reading a gate failure — `reason` and its facts (SA-0MVTET8KQ0031R6Z)

### Reading a gate failure: `reason` and its facts (SA-0MVTET8KQ0031R6Z)

A red finish gate reports a machine-readable `reason` plus the facts that
decided it, on `test_phase` in the `--json` report and in the operator message.
Read `reason` **first** — it answers the only question that matters before you
act, and every reason never lands on `unknown` with an empty `failures` list.

| `reason` | What happened | What to do |
|----------|---------------|------------|
| `test_failure` | Real, parsable failing tests. | Fix the code. Structured failures always win: a genuine failure is never reported as infrastructure. |
| `timeout` | The suite exceeded `timeoutPerCommand` and was stopped. | Raise `timeoutPerCommand` in `.pi/test-config.json` with headroom over a green run's `elapsed_seconds`, then re-run. |
| `killed` | The child was signal-terminated (OOM kill, worker/supervisor crash) with no test result. | Treat as host/infrastructure: read the output tail, re-run. Do **not** "fix" a test. |
| `unparsed` | The suite exited non-zero and no test failure could be parsed (bad flag, unloadable config, missing wrapper). A failing **Vitest** test — browser mode included — parses into structured failures, so it is `test_failure`, never this. | Read `command` and the output tail: the command or its configuration is wrong, not a test. |
| `slot_contention` | No host test slot within the bounded wait (`slot_busy`). | Wait a staggered delay, or raise `TEST_LOCK_TIMEOUT`. The wait is reported separately from execution. |
| `infrastructure` | Explained by a runner notice but not attributable to a test (includes a live-repo mutation). | Read the notices; the checkout may have been mutated by a concurrent session. |
| `unknown` | Last resort: no structured failure, no notice and no executed command. | Re-run the suite with the test skill to obtain diagnostics. |

A non-zero Vitest run whose failed-test output was trimmed by the gate's
1200-character tail down to a bare `❯ <file>:<line>:<col>` frame (the `FAIL`
header and `AssertionError:` line lost, e.g. to a long README diff in the
assertion message) is still `test_failure`, never `unparsed`: the frame is the
failure's surviving signal and is reported as the failing location
(`gate_reason.vitest_frame_location`, SA-0MWDLPC3F005S9S2). The frame fallback
replaces only the `unparsed` outcome — timeout, killed, slot-contention and
infrastructure verdicts are decided first and are never reclassified by a
surviving frame.

The deciding **fact fields** accompany every classified failure:

| Field | Unit / meaning |
|-------|----------------|
| `configured_timeout` | Seconds — the `timeoutPerCommand` that was applied. |
| `elapsed_seconds` | Seconds — wall time of the command execution **only**. `null` (never `0`) when nothing executed (fully cached, or the slot wait expired before the spawn). |
| `slot_wait_seconds` | Seconds — host test-slot queue wait, measured once by the pacer and **never** folded into `elapsed_seconds`. On a slot-busy result it is the elapsed bounded wait. |
| `command` | The suite command that was run. |
| `exit_code` | The process exit code, reported only when a suite actually reported one (negative means signal-terminated). |
| `signal` | The terminating signal number when the child was killed. |

The same vocabulary is documented for the runner's notice codes in
[docs/dev/test-skill-reference.md](../../docs/dev/test-skill-reference.md#notice-codes-stable-strings)
and for the gate's classification rules in
[docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#gate-failure-diagnostics-wl-0mvgut787000lndg);
a docs-vs-source consistency test (`$(skill_path implement)/tests/test_gate_classification_docs.py`)
fails if a documented reason, notice code or fact field no longer exists in the
code — or if a new one is left undocumented.

### Relocated: Status Safety & Abort Handling

## Status Safety & Abort Handling

### Critical Rule: Always Reset Status on Abort

When an implementation is aborted, interrupted, or fails before the final
commit/push step, the item can remain stuck at `in_progress`, blocking other
agents. **Every abort/failure path MUST reset status to `open`** to release
the lock.

### Mandatory Abort Pattern

1. **Reset to open:** `StatusLifecycle.update_status(<work-item-id>, "open")`
2. **Stop execution:** Return control to the operator with a clear explanation

> `in_progress` items are filtered by `wl next`; an orphaned one blocks work.

### Abort Scenarios

The implement skill covers **five** abort/failure scenarios: (1) dirty work
tree abort, (2) definition gate failure (unclear scope, untestable ACs), (3)
user-initiated abort, (4) error/exception during implementation, (5)
unexpected termination (covered by the Final cleanup step).

> **Status reset is conditional, not blind:** `_safety_reset_if_in_progress()`
> resets to `open` **only if** currently `in-progress`; SIGINT/SIGTERM during
> any phase releases the item via `os._exit`.

### Error/exception handling (abort on unexpected errors)

On unexpected error (API/network failure, exception): (1) reset to open
(`StatusLifecycle.update_status(<work-item-id>, "open")`); (2) log it
(`wl comment add <work-item-id> --comment "Error: <description>" --author "<AGENT>" --json`);
(3) return control with details; (4) operator may retry if transient.

### User-initiated abort

If the operator cancels after Step 2: reset to `open`
(`StatusLifecycle.update_status(<work-item-id>, "open")`), return control, and
document: `wl comment add <work-item-id> --comment "Aborted by operator" --author "<AGENT>" --json`.

### Recoverable interruption (interrupted after the push)

An `implement.py finish` interrupted **after** its commit/push but **before**
the final lifecycle write leaves the item `open` with the assignee cleared —
never `completed`/`in_review` for unfinished work — and records one comment
starting `Run interrupted:` that names the commit (marked `pushed to dev` or
`committed locally, not pushed`), the branch, whether the worktree survived,
and the command that resumes (SA-0MVXUSJJY009HMQ0). Retry with:

```bash
python3 $(skill_path implement)/scripts/implement.py finish <id>   # tree retained
python3 $(skill_path implement)/scripts/implement.py start <id>    # tree removed; then finish
python3 $(skill_path implement)/scripts/implement.py finish <id>
```

A commit that already reached `dev` makes the branch diff-free, so the retry
converges through the ordinary no-op-push path. Both the interruption record
and the completion comment are deduplicated on a stable marker plus the
commit hash, so a recovery never stacks a duplicate completion comment or a
second terminal transition in one run.

### Relocated: Step 2 — Safety gate: handle dirty working tree

`implement.py start` performs this gate automatically, after it fetches the
work item; the agent does not need to create the worktree manually.

- Run `git rev-parse --is-inside-work-tree` (worktree?) and
  `git status --porcelain=v1 -b` (uncommitted changes?).

**CRITICAL: Never stash, commit, or revert the user's uncommitted changes
without explicit permission** — they may be user-authored work; stashing them
without asking can strand that work and is forbidden. When uncommitted changes
exist, STOP and ask the operator how to proceed (commit, stash, revert, or
abort); act only after the operator explicitly chooses.

`implement.py start` implements this rule as a **Key-Files-aware dirty-tree
gate** (SA-0MV0NSOGE000OSMR). After fetching the work item it parses the
description's Key Files section (any of `## Key Files`, `## Key Files
(predicted)` or `**Key Files:**`) and compares every dirty path against those
paths:

- **Dirty files demonstrably irrelevant** (no overlap with Key Files): the
  script proceeds, creates a clean worktree from `HEAD`, leaves the dirty
  files untouched in the main checkout, logs the decision and the exact paths
  left behind in a work-item comment, and reports `dirty_worktree: false`.
  No operator intervention is required.
- **Any dirty file overlaps Key Files, or no Key Files section is present**
  (relevance cannot be judged): the script aborts with the original
  operator-ask behaviour, resets the work item to `open`, and creates no
  worktree. The agent must stop and ask the operator.

The gate protects the **main checkout** only. When `implement.py start` is
invoked from inside a linked worktree (e.g. resuming a driven child), the
gate is skipped: any dirty files there are the agent's own in-progress work.

- **Inside a worktree:** `.worklog/`-only → carry forward; otherwise resume
  normally (the main-checkout gate is skipped); never stash/commit/revert
  unilaterally.
- **Main checkout:** `.worklog/`-only → carry forward; otherwise rely on the
  Key-Files-aware gate above — it creates the worktree for isolation without
  touching the user's changes. If dirty files prevent worktree creation, stop
  and ask the operator (act only on their explicit choice).
- **Project-declared expected-dirty paths** (e.g. `.llm-wiki/`, declared via
  `.pi/skills_extensions/implement/extension.json` → `ignoreDirtyPaths`) do
  not stop the gate. Treat them as read-only background state: never stash,
  commit or revert them. Any dirty path outside the declaration still stops
  the workflow (see [Project-local extensions](#project-local-extensions)).

On abort: `StatusLifecycle.update_status(<work-item-id>, "open")`

### Relocated: Step 3 — Stash hygiene gate (warn on orphaned stashes)

After the dirty-tree check passes, `implement.py start` inspects
`git stash list` on the main checkout. Stashes that reference an open work
item (e.g. `stash@{0}: On dev: WIP: partial SA-0XXXXXXX`) are matched and
not flagged. Stashes with no work-item reference, or where the referenced
work item is not in an open state, are reported as **orphaned**.

- Orphaned stashes trigger a **WARNING** (not a hard error) — the gate is
  fail-open. Run with `--allow-orphaned-stashes` to acknowledge and proceed.
- Each orphaned stash should be triaged: restore-and-commit via a proper work
  item if valuable, or delete if stale. See the recovery playbook below.
- The hygiene check is also available as a periodic script:
  `scripts/hygiene_check.sh` (run via cron, CI, or manually).

**Example warning:**

```
⚠  Orphaned stash(es) detected
============================================================
WARNING: 1 orphaned stash(es) detected on the main checkout.

Orphaned stashes:
  - stash@{1}: On dev: WIP: forgotten experiment

Triage these stashes (restore-and-commit via a proper work item, or delete if stale).
Proceed anyway with --allow-orphaned-stashes.
============================================================
```

### Relocated: Step 5 — Create a worktree from dev and branch inside it

> **MANDATORY — worktree requirement:** All implementation work MUST be done
> in a git worktree created from `dev` — never edit, commit, or push from the
> main checkout. `implement.py finish` refuses if it detects changes outside
> the worktree; `implement.py start` creates it for you — `cd` into it and do
> all work there.
>
> **`cwd` is not sufficient.** Before your first write, verify you are
> *operating in* the worktree and that every write/edit path resolves inside
> it:
>
> ```bash
> expected="$(pwd)"   # after `cd` into .worklog/worktrees/wl-<WIP-id>-<slug>
> test "$(git rev-parse --show-toplevel)" = "$expected" \
>   || { echo "REFUSING: not inside the worktree"; exit 1; }
> # Driven child sessions can assert the injected root instead:
> test "$(git rev-parse --show-toplevel)" = "$IMPLEMENT_WORKTREE_PATH" || exit 1
> ```
>
> Never edit through an absolute path under the main checkout (e.g.
> `/…/main-checkout/src/…`) — `cwd` is only a hint an agent can override per
> command. `phase_parent`/`drive` detect a driven child whose work landed in
> the main checkout and fail closed, naming the offending paths. See
> [docs/dev/worktree-isolation.md](../../docs/dev/worktree-isolation.md) for
> the `wl`-vs-edits split (run `wl` from inside the worktree with
> `wl --worklog-dir <main-checkout>/.worklog …`; never `cd` to the main
> checkout to edit).

```bash
git worktree add --track -b wl-<WIP-id>-<short-slug> .worklog/worktrees/wl-<WIP-id>-<short-slug> dev
cd .worklog/worktrees/wl-<WIP-id>-<short-slug>
```

> **Resume is `cwd`-independent.** The default worktree path is relative to
> the **main checkout** (`.worklog/worktrees/wl-<id>-<slug>`) and
> `implement.py start` resolves it against the main checkout root, never
> against `cwd`. Running `start <id>` from inside the item's own worktree
> (the driven-child / post-crash resume) therefore resumes the registered
> tree instead of resolving a doubly-nested
> `<worktree>/.worklog/worktrees/…` path and failing in `git worktree add`
> (SA-0MVXUGXS5006M3HF). `--worktree-path` keeps its historical semantics:
> an absolute override is used as given, a relative one resolves against
> `cwd`.

> **Orphaned-branch reconciliation.** `implement.py abort` removes the
> worktree directory but deliberately leaves the `wl-<id>-<slug>` branch, so a
> later `start` can find the tree absent while the branch still exists. Before
> registering the tree, `start` reconciles that branch
> (`reconcile_orphaned_branch`, reported as
> `report["steps"]["branch_reconciliation"]`): a branch with **no** commits
> beyond the resolved base is deleted and recreated from the base; a branch
> **ahead** of the base is preserved by re-attaching the worktree to it
> (a crashed run's commits are never discarded); a branch checked out in
> another worktree is a **conflict** — `start` refuses, names the holding
> worktree and resets the item to `open` instead of taking it over silently
> (VC-0MXAPAGZM000M33B). This holds for a direct `start` and for the
> `parent`/`drive` phases, which invoke the same `start` path.

> **`node_modules` is a worktree-local link farm:** `implement.py start`
> materialises `<worktree>/node_modules` as a **real directory** (not a
> whole-directory symlink) holding one symlink per entry of the main
> checkout's `node_modules`. Scoped packages (`@types/*`, `@worklog/*`, …) get
> a real scope directory with one symlink per package, and `.bin` is linked as
> a whole directory. Workspace packages consumed by path (e.g.
> `@worklog/shared`) are **overridden to the worktree's own `packages/*`**
> (discovered from the `workspaces` field), so every import — tests,
> `src/**`, and spawned CLI subprocesses — resolves to the code in *this*
> worktree instead of the main checkout's gitignored `dist` (introduced as a
> whole-directory symlink by SA-0MSGS763C006SM1B; superseded by this link farm
> in SA-0MVPI400Y001FOM1).
>
> **Resolution order:** `<worktree>/node_modules/<pkg>` → (symlink) the main
> checkout's `node_modules/<pkg>` for third-party dependencies, but → the
> worktree's `packages/<pkg>` for workspace packages consumed by path. The
> step is idempotent and re-materialises entries when the main checkout's
> dependency set changes. It also links **nested** `node_modules` directories
> whose parent package directory already exists in the worktree
> (`<worktree>/<pkg>/node_modules -> <main-checkout>/<pkg>/node_modules`,
> OSL-0MUFG3PJA00379CT). Discovery is bounded — it prunes `.git`/`.worklog`
> and never descends into a dependency tree; existing entries are never
> overwritten and a missing parent package directory is never fabricated.
> Repositories without a workspace package consumed by path degrade to the
> previous whole-directory symlink.
>
> **Refresh command.** After the main checkout's dependency set changes,
> re-run the link step by running `implement.py start <work-item-id>` (or
> `implement.py parent`/`drive`) from the **main checkout**; the step is
> idempotent, so an existing worktree is reconciled in place. The `start`
> JSON report records the outcome under `node_modules` (`link_created`) and
> `shared_resolution` / `shared_resolution_ok`.
>
> **Stale-resolution failure signature.** If a worktree changes
> `packages/shared/src/**` while `@worklog/shared` still resolves to the main
> checkout's `packages/shared` (a pre-link-farm worktree, a missing farm, or
> a stale one), the gate tests the wrong code:
>
> - **false red** — a correct new shared export is invisible; a test that
>   spies on it fails with “spy never called” (the WL-0MVK6S4HM005GBCO
>   symptom);
> - **false green** — a broken shared change still passes.
>
> `implement.py finish` now **fails closed** in this case (after the build,
> before the test gate) with a message naming the stale
> `<main-checkout>/packages/shared/dist` path and the remediation: re-run
> `implement.py start <work-item-id>` from the main checkout to refresh the
> link farm, then rebuild and re-run `finish` (SA-0MVPI41SR008JYXL). Repos
> without a workspace shared package no-op.
>
> **Do NOT run `npm install` inside a worktree** — writes pass through the
> farm into the shared install and corrupt it, and the link farm needs no
> install. A branch that changes `package.json` still resolves the main
> checkout's dependencies; reinstall in the main checkout if that matters.
>
> **The manual `rsync` workaround is superseded.** Copying a worktree's
> `packages/shared/dist` into the main checkout mutates the `dist` that the
> live `wl` CLI and every concurrent worktree execute (the
> WL-0MQRBT8BS00355AB incident class) and is no longer needed: the link farm
> makes the worktree's own build visible to its gate.

> **Git submodules are auto-initialised, before the `node_modules` passes:**
> `implement.py start` runs ``git submodule update --init --recursive`` inside the
> new worktree (SA-0MSN52GGN002B0AZ) **before** it materialises the root link farm
> or any nested ``node_modules`` symlink (SA-0MVTOR53E003IIEQ). A nested
> ``node_modules`` symlink created inside a still-empty gitlink makes the clone
> fail ("destination path already exists and is not an empty directory"), and that
> failure is fail-open, so the worktree silently kept an uninitialised submodule
> and every build died on the submodule's imports. See
> [submodule bootstrap ordering](#relocated-submodule-bootstrap-ordering-sa-0mbtor53e003iieq).
> Failures produce a ``WARNING`` log message but **do not abort** — the worktree
> remains usable (best-effort). Repos without ``.gitmodules`` are unaffected.

**Shared-package build at start (SA-0MWHUVJFO009R9EC, WL-0MW3EDP6D002U6V4).**
Because the link farm points `@worklog/shared` at the worktree's own
`packages/shared`, and `dist/` is gitignored, a fresh worktree has no build
output and every TypeScript import of the package fails until someone builds by
hand. `start` runs `_ensure_shared_build` after the link step:
freshness-based and unconditional on the change set (producer decision Q2=A) —
it builds `packages/shared/dist` when it is missing or older than the newest
`packages/shared/src/**` file, skips when fresh, and is a no-op for a repo
without a workspace shared package. It only ever builds the worktree's own
copy (never the main checkout) and only when the worktree resolves the package
locally. The single `_newest_mtime` / `_shared_dist_freshness` helper is
shared with the stale-resolution guard (WL-0MW8G1X3V007CGAE). The step is
best-effort: a build failure does not abort `start`, but the report records one
actionable diagnostic naming `npm run build:shared` and the resolved
`packages/shared` path (`report["steps"]["shared_build"]`, mirrored as
`shared_build`) — never a cascade of import errors. Regression pins:
`skill/implement/tests/test_worktree_shared_build.py`.

**Content-addressed build cache shared across worktrees (SA-0MXP8JP250008CSV).**
Because every worktree rebuilds its own gitignored `packages/shared/dist` at
`start`, at `finish` and again after a recovery rebase, identical trees paid
for the same cold build repeatedly. `skill/build_cache.py` stores that output
under a key hashed from the package **inputs** — `packages/shared/src/**`
contents, the repository lockfile(s), the build config (root and shared
`package.json` plus every `tsconfig*.json`), and the toolchain version (`node`,
`npm`, installed `typescript`) — in the repository's shared namespace
(`<main>/.worklog/build-cache` for linked worktrees, else
`<git-common-dir>/build-cache`, else a checkout-local `.build-cache`), mirroring
`test_cache.cache_dir`. Both `run_build` and `_ensure_shared_build` consult it:
a hit restores `packages/shared/dist` into the worktree and returns
`skipped: true` with `reason: "build_cache_hit"` and `cache_key` (start reports
action `cache_hit`), and the `build` timing phase is entered only when a real
build runs, so a cache hit leaves the finish Timing Report's build phase
absent. A hit is served only when the recomputed key equals the entry's key and
the entry passes full manifest validation (no missing/extra/tampered file);
missing, partial, corrupt or unresolvable inputs (including an unavailable
toolchain) fall back to a real build — fail-closed. Writers assemble entries
in a private `.publish.*` temp directory and publish atomically, so concurrent
same-key writers never corrupt an entry. The `built_tree`/`churn` reporting and
the post-rebase/freshness-guard rebuild path are unchanged. Regression pins:
`skill/implement/tests/test_build_cache_reuse.py`.

See [AGENTS_GLOBAL](../../AGENTS_GLOBAL.md#implement-the-work-item).

### Relocated: Submodule bootstrap ordering (SA-0MVTOR53E003IIEQ)

The start phase orders its bootstrap passes as
``submodules → root node_modules link farm → nested node_modules symlinks``.
The order is a correctness requirement, not a preference:

- ``git worktree add`` materialises a submodule (gitlink) as an **empty**
  directory, so a nested-symlink pass that runs first fills ``<wt>/<sub>/``
  with ``node_modules`` and ``git submodule update --init`` then refuses to
  clone (``destination path … already exists and is not an empty directory``).
- The submodule step is fail-open (SA-0MSN52GGN002B0AZ AC2), so a failed clone
  only warns: ``start`` reported success while the worktree held an
  uninitialised submodule and every ``tsc``/build died on its imports. The
  defect recurred four times across ``tce-the-rising`` child sessions
  (RISE-0MVZBUE5R0026M95, RISE-0MVTOVFW2009MOLJ, RISE-0MVZDTLEH002KS29,
  RISE-0MWRUYNTF0028CS2).
- A nested symlink **inside** a checked-out submodule is allowed (the submodule
  may own dependencies the root install lacks) but is covered by the
  submodule's own ``info/exclude``: the reference ``node_modules/`` pattern has
  a trailing slash and matches a *directory*, never a *symlink*, so without the
  exclude entry the superproject reports ``M <sub>`` and the worktree looks
  dirty.
- A resumed worktree left broken by the old ordering is self-healed: a declared
  submodule directory holding **only** ``node_modules`` symlinks and no
  ``.git`` is cleared before the clone. Any other content is left untouched (the
  fail-open warning then reports the genuine conflict).

Implementation: ``_iter_declared_submodule_paths`` (``.gitmodules`` read with
``configparser``, no extra subprocess), ``_enclosing_submodule_path``,
``_ensure_worktree_local_exclude_entry`` and
``_clear_placeholder_submodule_dirs``. Regression suite:
``tests/test_implement_submodule_ordering.py``.

### Relocated: Step 6.1 — Parent recursion (epic/parent items only)

**Preferred: drive every child in one invocation.** Run:

```bash
python3 $(skill_path implement)/scripts/implement.py drive <parent-id>
```

Pane-driving flags and variables (opt-in; headless `pi -p` stays the
default for every caller that does not opt in):

| Flag / variable | Effect |
|---|---|
| `--pane-sessions` | Drive each child as an interactive Pi TUI agent in a sibling Herdr pane of the calling tab. Requires Herdr (`HERDR_ENV=1` **and** a resolvable herdr binary). |
| `--no-pane-sessions` | Force the headless `pi -p` spawner; wins over an ambient `IMPLEMENT_DRIVE_PANE_SESSIONS=1`. |
| `IMPLEMENT_DRIVE_PANE_SESSIONS=1` | Environment equivalent of `--pane-sessions` (for a repeated/scripted drive). |
| `--focus` / `--no-focus` | Whether each new child pane takes focus (**default `--no-focus`**: driving an epic never moves the operator's focus). |
| `IMPLEMENT_DRIVE_ACTIVE=1` | Set by the driver on the child session (recursion guard; it also defers that child's worktree removal to the driver). |
| `IMPLEMENT_WORKTREE_PATH` | Set on the child session to its own worktree root, so the child can verify where it writes. |
| `IMPLEMENT_DRIVE_PROVIDER` + `IMPLEMENT_DRIVE_MODEL` | Pin the child-session model to a concrete, available `provider/model` pair. Both variables must be set **together**: a half-set pair is a hard error naming the unset variable, never a fall-through to a lower source. A fully-set pair is **terminal** — honoured or refused, never silently swapped for an ambient/settings model. The pair is validated against `pi --list-models` once per run, before the first spawn; an unresolvable value refuses the chain (naming the pattern and the available providers) without consuming the infra-retry budget. |

Model-resolution precedence (the explicit `IMPLEMENT_DRIVE_*` pin is
terminal — honoured or refused, never silently swapped; the remaining
sources are fallbacks used only when no pin is set):
`IMPLEMENT_DRIVE_PROVIDER`/`IMPLEMENT_DRIVE_MODEL` → the driver's own
`PI_PROVIDER`/`PI_MODEL` (an ambient half-set pair is skipped) → Pi settings
`defaultProvider`/`defaultModel` (the project `.pi/settings.json`, else the
global Pi config) → fail closed. The resolved pair is then passed explicitly
on both transports (`--provider <provider> --model <model>`); see *Drive model
resolution and fast fail* and *Model resolution fails fast*.

`phase_drive()` loops over `phase_parent` reports and, for every startable
child, spawns a **fresh Pi session** (`pi -p "/skill:implement <child>"
--provider <provider> --model <model>`) in that child's own worktree, waits
for it to exit, then continues. A single
`drive` call therefore completes every child and advances the parent, while
each child keeps its own clean context window and its own worktree. Options:
`--json` (machine-readable per-child report), `--max-child-sessions N`
(default 1) to bound retries, `--finish-attempt-limit N` (default: the
`--max-child-sessions` value) to bound failing `finish` retries,
`--infra-retry-limit N` (default `5`) to bound transient
infrastructure-refusal `finish` retries on a separate budget with backoff,
`--child-timeout S` (default 3600),
`--finalise-stranded` (opt-in, evidence-gated finalisation of stranded
children — see below), and `--pane-sessions` / `--no-pane-sessions` with
`--focus` / `--no-focus` (default `--no-focus`). When no Pi executable is
available it stops with actionable manual instructions rather than silently
skipping a child (`IMPLEMENT_DRIVE_PI_BIN` overrides the binary). A driven
session is marked `IMPLEMENT_DRIVE_ACTIVE=1` and refuses to re-enter `drive`.

**Pane transport (opt-in, fail-open).** With `--pane-sessions` (or
`IMPLEMENT_DRIVE_PANE_SESSIONS=1`) **and** Herdr detected (`HERDR_ENV=1` plus a
resolvable herdr binary), each child is instead driven as an interactive Pi TUI
agent in a sibling pane of the calling tab: `herdr pane split --current --cwd
<child worktree>` → `herdr agent start … -- --provider <provider> --model
<model> --approve --no-extensions` →
`herdr agent prompt … "/skill:implement <child>" --wait`. The child pane gets
`IMPLEMENT_DRIVE_ACTIVE=1` and `IMPLEMENT_WORKTREE_PATH` but never the driving
session's `PI_SESSION_ID` / `PI_SESSION_FILE`. Focus never moves unless
`--focus` is passed. Without Herdr or without the opt-in, drive uses the
headless `pi -p` spawner unchanged — so automated callers (downtime worker,
audit dispatch, CI) are unaffected. Child terminality is still decided by the
next `phase_parent` stage re-read, never by process exit.

**A driven pane is closed or retained — never leaked
(SA-0MVPHZ1CI0045QR0).** The agent's settled state
(`agent prompt … --wait --until done --until blocked`) is a fast-path signal,
not the verdict: once the next `phase_parent` re-read confirms the child is
terminal, the pane is closed (`pane close <id>`). A pane whose child the parent
still sees non-terminal is kept, titled ⚠️ and listed in
`report["retained_panes"]` with its `herdr pane read <id>` remedy. An agent
that reports `blocked` **stops the chain**: `blocked_child` / `blocked_pane`
are recorded, the pane is **deliberately left open for inspection** and titled
🚫, and the message names it. A timeout closes the pane (after reconciling the
child's real stage) and stops the chain; any other failed session keeps its
pane as evidence.
Completion is never inferred from process exit. Every `children_driven` entry
carries `transport` and `pane_id` (`None` for the headless transport), and the
human summary lists retained panes with their inspection remedy.

**Worked example — driving an epic in a Herdr tab.** From a Pi session running
in a Herdr pane, in the epic's project:

```bash
python3 $(skill_path implement)/scripts/implement.py drive SA-0MVLKHY27005UK40 --pane-sessions
```

What the operator sees: one sibling pane opens to the **right** of the calling
pane for each child (never a new tab or workspace), running an interactive Pi
TUI agent named `drive-<child-id>`; focus stays in the invoking pane because
the default is `--no-focus`. The invoking pane prints a `transport: pane, pane
<id>` line per driven child, and closes that child's pane once the next
`phase_parent` re-read confirms the child is terminal.

A child agent that settles **`blocked`** needs a human decision: the chain
stops, `report["blocked_child"]` / `report["blocked_pane"]` name it, the pane
is **left open** and titled 🚫, and the message names the pane to look at. Read
it with the reported remedy:

```bash
herdr pane read <pane_id>     # retained_panes[].remedy prints this exact command
```

After intervening (answering in that pane, or resolving the blocker with
`wl`), re-run the **same** `drive` command. Terminal children are skipped and
the chain resumes at the first child with work left; a pane session that is
still alive holds its child's per-child lock, so the re-run reports that child
as `skipped-held` (naming the holder) instead of racing it.

**The driver owns the child's worktree (SA-0MVTE8XAJ002IUDR).** A driven
child's `finish` defers worktree removal (the tree is that session's own cwd,
so deleting it inside `finish` breaks every later command). Once the child's
session has exited, `drive` removes the tree itself — only when the child is
terminal **and** the tree is clean, never while a session may still be alive.
A non-terminal or dirty tree is retained and named in
`report["retained_worktrees"]` with the exact `git worktree remove … && git
worktree prune` remedy, and leftover trees of terminal children are swept at
the start of the next drive (recorded in `report["worktree_sweep"]`).

**A timeout is a bound, not a verdict (SA-0MVHXWLPG007OQVN).** After a failed
child spawn (timeout or non-zero exit) `drive` re-fetches the child and
classifies it: a child that already reached a terminal state is recorded as
`completed-late` and the chain continues; a genuinely incomplete child keeps
the hard failure. Report vocabulary, per-child entry fields and the stranded
child handling:

| `result` | Meaning |
|---|---|
| `finished` | The child session exited successfully. |
| `completed-late` | The session timed out/failed **but** the child is terminal (status `completed`/`done`/`in_review`, stage `in_review`, or soft-deleted). The chain continues. |
| `terminal-reconciled` | The child's `finish` failed but the child was already terminal; recorded as done, the chain continues. |
| `reset-for-retry` | The child was non-terminal after its finish-attempt bound; its worktree was reset to the parent-branch HEAD and its status set back to `open` for a fresh session. Only reachable for **uncommitted** WIP: a worktree carrying commits is preserved on `refs/wip/<id>`, never reset. |
| `finalised` | A stranded child was finalised via `--finalise-stranded` (verified pushed commit, still in-progress, no other agent, clean worktree). The chain continues. |
| `failed` | The child is not terminal — the chain stops and `failed_child` is set. |

Spawn-failure entries additionally carry `timed_out`, `timeout_seconds`,
`terminal`, `terminal_status` and `terminal_stage`; `report["completed_late"]`
counts the completed-late children and the summary message states how many
completed late. A non-terminal child whose work is already on the parent
branch appears in `report["stranded_children"]` with its pushed-commit
evidence (read-only: report plus one parent comment, no status mutation).
`--finalise-stranded` additionally finalises such children through
`StatusLifecycle` (`completed`/`in_review`) when every safety gate holds, and
lists them in `report["finalised_children"]`.

**A failing `finish` is bounded, reconciled, then reset
(SA-0MVLIZ33M009C5QY).** A child whose worktree is dirty after a dead session
makes `phase_parent` re-run the same failing `finish`, which used to livelock
the epic. Every failing `finish` is first **classified** by the single,
table-driven classifier `classify_finish_failure` into one of three kinds:

- `infrastructure` — a transient refusal that self-clears (a concurrent
  session's local-`dev` fast-forward, a held main-checkout lock, a dropped
  push connection, a failed ancestry assertion);
- `gate` — a genuine failure (red tests, a failed build, a
  worktree-placement violation, an empty diff);
- `unknown` — anything not listed in either vocabulary, which **fails
  safe**: it is never `infrastructure`, so drive can never retry an
  unclassified failure as infrastructure.

`phase_drive` recovers within per-child bounds, in this order:

- **1. Infrastructure retries — `--infra-retry-limit N`** (default `5`): a
   refusal classified `infrastructure` is retried on its **own** bounded
   budget with exponential backoff (2 s doubling to a 30 s cap) — it never
   consumes the finish-attempt budget and **never spawns a session**: the
   loop just re-runs `parent`. Each retry records a `children_driven` entry
   with `result: "infra-retry"` (plus `step`/`reason`).
- **2. Bounded finish retries — `--finish-attempt-limit N`** (default: the
   `--max-child-sessions` value): genuine failing `finish` executions are
   counted per child in `finish_attempts` and never exceed the bound.
- **3. Terminal reconciliation — `terminal-reconciled`**: when the bound is
   exhausted the child is re-fetched with `wl show`; a child that reached a
   terminal state anyway is recorded as done — never finished, reset or
   re-spawned.
- **4. Reset for retry — `reset-for-retry`** (at most once per child per
   invocation): a genuinely non-terminal child's **own** worktree is reset
   to the parent-branch HEAD (`git reset --hard <parent_branch>` + `git
   clean -fd`, isolation-gated) and its status set back to `open` via
   `StatusLifecycle`, with an audit comment naming the failure (with the
   classified failing `finish` step/reason when available), the reset and
   the discarded file list (never a commit hash). `reset-for-retry` is
   limited to **uncommitted** WIP: a worktree that carries commits is
   **preserved** — the **commit-preservation gate** parks its tip on
   `refs/wip/<id>` before any destructive command runs, refuses the reset,
   reports the preservation in `report["preserved_refs"]`
   (`{id, ref, commit}`) and stops the chain — a committed slice is never
   discarded by the recovery path.

Every verdict — `infra-retry`, `reset-for-retry`, `terminal-reconciled` and
the chain-stop messages — names the real failing `finish` step and reason
(`"<step>: <reason>"`, e.g. `local_dev_fast_forward: local_dev_diverged`),
plus the main-checkout lock holder and/or the guard's offending paths and
competing work item when the failing `finish` report carries them, instead of
a bare `Failed to finish child <id>` (LP-0MVWEP37K000JU0O, parent AC5). The
report surface grows accordingly: the failing parent report carries
`finish_failure` (`{kind, step, reason, message, steps}`); the drive report
adds `infra_retries` (per-child retry counts), `infra_retry_limit` (the
applied bound) and `preserved_refs` (the preservation entries) — all
additions are additive, existing keys keep their meaning and types.
`parent_advanced: false` therefore always means
real non-terminal or blocked work remains. Full contract:
[docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#drive-failure-recovery-bounded-finish-attempts-reconciliation-and-reset).

> **Child sessions run extensions-disabled.** The spawner builds
> `pi -p "/skill:implement <child>" [--provider <provider> --model <model>]
> --approve --no-extensions` so a globally
> installed `turn_end` extension cannot trip Pi core's
> `_dispatchTurnEndBoundary` and flood the child's captured stderr
> (SA-0MUY9PYBD009Y7J5). Rationale, root cause and scope limits:
> [docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#why-driven-child-sessions-run-with-extensions-disabled-sa-0muy9pybd009y7j5).

**Manual fallback: one `parent` invocation per child.** If you cannot spawn
sessions (e.g. headless tooling), recurse manually. A parent invocation
recurses into its children automatically. Run:

```bash
python3 $(skill_path implement)/scripts/implement.py parent <parent-id>
```

(`implement.py parent` — orchestrated by `phase_parent()`):

- **No children** → behaves like a leaf: use the standard `start`/`finish`
  workflow unchanged.
- **All children terminal** (`in_review`/`completed`/`done`) → the parent is
  advanced to `completed`/`in_review` (existing Step 6.1 advancement
  retained) and a per-child summary (ids, statuses) is commented.
- **Children remain** → `phase_parent` walks **all** children in dependency
  order in a single pass: it finishes every child whose worktree already
  contains changes, and starts the next unimplemented child. The report
  carries `children_processed` (per-child action/status), the started child
  (`next_child` plus its `worktree_path`/`branch`), or the parent
  advancement when every child is terminal.
- **The invoked item is itself blocked** → when the parent's **own** outbound
  (`depends-on`) blocker is unmet, or its own `status` is `blocked`, every
  child is reported as `blocked-parent` and **nothing** is started: no child
  claim, no worktree, no code. The report carries `parent_blocked_by` (blocker
  ids + statuses), `parent_blocked_reason` (`outbound-dependency`,
  `status-blocked`, or both joined by `+`), `blocked: true`, no `next_child`
  and no `parent_advanced`; `success` stays true because a blocked wait is not
  a failure. `drive` forwards the same fields and spawns no session. A
  `blocked` status with no unmet recorded dependency is still honoured (never
  silently overridden); the message names the remedy — `wl update <id>
  --status open` — because `wl dep add` sets `blocked` automatically and
  nothing clears it when the dependency completes.

**The invoked item's own outbound edges gate starting
(SA-0MVS1QS9J009DGPT).** `phase_parent`/`phase_drive` and `phase_start` all
resolve `wl_dep_blockers(<the invoked item>)` before doing any work. An unmet
(non-terminal) blocker — `_is_terminal_child` semantics, so `in_review`,
`completed`, `done`, `deleted` and soft-deleted items are terminal — means the
item waits. A producer's `depends-on` edge (or a `blocked` status) is therefore
never silently overridden: a blocked epic can no longer start editing files an
in-progress dependency still owns. This mirrors `wl next`, which skips
dependency-blocked items.

Scope of the gate: **same-project** edges (the same id prefix, e.g. `SA-` on
`SA-`) gate. An edge to another project (e.g. `OSL-…` on an `SA-…` item) is a
**coordination note**, reported in `coordination_blockers` and never blocking
— that is the SA-0MSQBM2FK005NW1T assumption, clarified here: it covers
*cross-project* edges only, **not** same-project edges recorded on the invoked
parent itself. A child blocked by a same-project item outside the epic is
reported as `blocked` (in `blocked_children`) and is not started — **unless
the outside blocker is eligible for auto-implementation**, in which case it is
auto-implemented first
([below](#auto-implementing-blocking-work-items-sa-0mx0jbrkg007zj8z)); `phase_start`
refuses the equivalent leaf case with the blocker list, before the claim, so no
orphaned `in_progress` item and no worktree are left behind. A child whose own
`status` is `blocked` is additionally re-validated against its `Blocked by …`
line (see *Blocked-child re-validation* below), so a prose/cross-project
blocker holds it instead of being a note.

Then implement that child by recursing into this procedure (steps 1–8), and
re-run `implement.py parent <parent-id>`. The parent phase **finishes the
previous child for you** (`phase_finish` in its own subprocess) and starts
the next one — do **not** call `implement.py finish` separately. Repeat until
the parent reports all children terminal. Each child is implemented in its
own worktree (never the main checkout); sequential children reuse/rotate the
`.worklog/worktrees` machinery. (With `drive` this loop is performed for you;
the driven child session may call `finish` for its own item — `start` resumes
the pre-created worktree idempotently from **either** `cwd` — the main
checkout or inside the worktree — because the default worktree path is
resolved against the main checkout root, not `cwd`.)

**Blocked-child re-validation and its report vocabulary
(SA-0MVTUFL0U0000NV2).** A `blocked` child is re-validated on every run
instead of being treated as startable or honoured forever.

- **`Blocked by` parsing rule (narrow).** Every explicit `Blocked by …` line
  is read — case-insensitive, tolerating the bold/labelled form
  (`**Blocked by (SorraAgents):** `SA-…``) and a plain `Blocked by:` — and
  work-item ids from all matching lines are collected in first-seen order with
  duplicates collapsed. An `Unblock condition:` line or a `Related work` list
  is never parsed. Malformed or empty input yields "no blocker", never an
  exception: the verdict then stays fail-closed
  (`unvalidated`).
- **Parent-id exclusion.** When a `blocked` child's prose ``Blocked by`` line
  names the work item driving the parent (``parent_id``) or the child's own
  recorded ``parentId``, that id is **not** treated as a blocker — the child
  is startable once all *other* real blockers are terminal. The excluded id
  never reaches ``blocking_ids``, ``blocker_details``, ``external_blockers``,
  ``unresolved_blockers`` or ``stale_block_ids`` (SA-0MX0S170T00012IY).
- **Per-child fields** (`report["children"]` and the `children_processed`
  verdicts): `action: "skip-blocked"`, `blocking_ids` (the ids that hold it),
  `stale_block_ids`, `unvalidated`, `blocker_details`
  (`[{id, status, source: dependency|prose, resolved, hint}]`) and
  `unresolved_blockers` (the entries whose id could not be resolved).
- **Report-level fields:** `stale_blocks` (`[{id, blocking_ids}]`),
  `unvalidated_blocks` (`[{id, reason}]`) and
  `unresolved_blockers` (`{child id: [blocker ids]}`). `blocked_children`
  keeps its existing id-list shape.
- **Messages.** The "no startable child" message names each blocked child's
  `blocking_ids`; an unresolved id is reported with where to check it
  ("check the owning project's worklog", with the id prefix as the hint).
- **`drive`.** A `skip-blocked` child is never spawned: `drive` forwards the
  verdicts as `blocked_child_details` (child id, status, `blocking_ids`,
  `stale`/`stale_block_ids`, `unvalidated`) alongside `blocked_children`, plus
  the report-level fields above, and its message names the blocking ids. If a
  parent report ever offered a `skip-blocked` child as `next_child`, the drive
  loop refuses to spawn it (no lock, no session) and stops.

> **Ineligible blockers only (SA-0MX0JBRKG007ZJ8Z).** The `skip-blocked` /
> `blocked_children` vocabulary above is retained for genuinely **ineligible**
> blockers (and for the `IMPLEMENT_NO_AUTO_BLOCKERS` opt-out); an eligible
> outside blocker is auto-implemented before the child. See
> [Auto-implementing blocking work items](#auto-implementing-blocking-work-items-sa-0mx0jbrkg007zj8z).

**Single-pass, subprocess-isolated orchestration.** Every child's start and
finish runs through `_invoke_implement` — a **separate `implement.py`
subprocess** invoked serially, never a direct in-process call. The main
agent process keeps a clean view of the chain: it emits a periodic per-child
progress update and a final summary (`children_processed`), and advances the
parent last. This reduces a run of *N* children to *N* `parent` invocations
(plus the initial one) instead of *2N* `start`/`finish` invocations.

**One session per child (session isolation).** Invoking `/skill:implement
<parent-id>` on an epic may start a **new Pi session for each child** — do
not implement every child in one accumulating session. Each child's session
opens with a clean context window containing only that child's work-item
description, acceptance criteria, and relevant context. Session isolation
layers on top of the subprocess-isolated orchestration above:

- **Serial, dependency order.** Children are still implemented serially with
  blocking items first; the dependency, cycle, and blocked-child guards
  below are unchanged.
- **Worktree isolation preserved.** Every child is still implemented in its
  own worktree created by `phase_start`; session and worktree isolation are
  independent and both apply.
- **Verify the worktree root before the first edit.** A driven child is
  spawned with `cwd=<child worktree>` and `IMPLEMENT_WORKTREE_PATH=<child
  worktree>`, but `cwd` is not sufficient — before writing, assert
  `test "$(git rev-parse --show-toplevel)" = "$IMPLEMENT_WORKTREE_PATH"` and
  keep every write/edit path inside that root. A child that writes to the main
  checkout is detected by the worktree placement guard below and fails closed.
  See [docs/dev/worktree-isolation.md](../../docs/dev/worktree-isolation.md).
- **Session logging.** Each new session comments on the child work item with
  its session id (`<agent_action> - Session ID: <pi_session_id> -
  <path_to_sessions_log>`), per the AGENTS.md session-logging convention.
- **Error isolation.** A failure in one child's session does not affect the
  other children's sessions: the failed child is reset to `open`, the parent
  phase reports which children succeeded and which failed, and
  already-completed siblings are never regressed.
- **Parent advanced last.** The parent is advanced to `completed`/`in_review`
  only after **all** child sessions have reached a terminal stage.

**One child = one holder (per-child lock).** A child's critical section —
work-item claim plus worktree creation/resume — is serialised by an exclusive
`fcntl.flock` at `<worklog>/locks/child-<id>.lock`, acquired in `phase_start`
before any mutation and held for the holder's lifetime. `drive`, `parent` and
a manual `start` all share this choke point:

- **A held child is never started twice.** If another live session owns the
  lock, the child is classified `skipped-held`: the report carries
  `action: "skipped-held"`, `skipped_held: true`, the holder identity in
  `held_by` (`agent`, `pid`, `session_id`, `started_at`) and the child in
  `held_children`, and **no session is spawned** for it. Nothing is written —
  no claim, no status/assignee change, no comment, no worktree change.
- **Ownership is a token, not a pid.** The holder exports
  `IMPLEMENT_CHILD_LOCK_TOKEN` to its subprocesses and to the driven child
  session, so the driver's own `parent` → `start` chain and the child session
  re-enter the lock instead of blocking on themselves.
- **Release is kernel-guaranteed.** Normal exit, exceptions and
  `SIGINT`/`SIGTERM` release the lock explicitly; `SIGKILL`/crash release it
  when the kernel closes the descriptor. A recorded holder whose pid is dead is
  reclaimed automatically with a logged warning naming it **and surfaced in the
  report** (`lock_reclaimed`, `reclaimed_from`, `lock_path`, `warnings`, also
  forwarded by `parent`/`drive`).
- **Not the same as `--assignee`.** A non-empty assignee is a human-visible
  scheduling hold; the lock is proof of a live process. Never infer a live
  holder from `assignee`, and never treat a live lock as an assignee.

Operators diagnose a held child from the report's `held_by` (and `lock_path` in
a `start` report) or by
reading `<worklog>/locks/child-<id>.lock`, then check `ps -p <pid>`; see
[docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#per-child-implementation-lock-sa-0mvq7vmrl00498yb).

This mirrors the "Epic/parent items — one session per child" guidance in
`AGENTS_GLOBAL.md`.

Guards (deterministic, in `phase_parent`):

- **Dependency order** — a child `blocked` by another item is implemented
  only after its blockers; the chain is resolved dependency-order correct.
- **The invoked item is never started while blocked** — the parent's own
  outbound blockers and its own `blocked` status are resolved *before* any
  child is classified; an unmet same-project outbound blocker or a `blocked`
  status yields the dedicated `blocked` verdict (`parent_blocked_by`) and no
  child worktree. `phase_start` applies the same outbound gate to a leaf,
  before the claim.
- **Cross-project edges on the invoked item are coordination notes** — an
  edge from the parent/leaf item to another project (different id prefix)
  never gates; it is reported in `coordination_blockers`. That is the
  SA-0MSQBM2FK005NW1T assumption and it is unchanged. It does **not** cover a
  `blocked` child's declared blocker: a cross-project id named on the child's
  explicit `Blocked by …` line holds that child's block
  (SA-0MVTUFL0U0000NV2), resolved through the prefix-to-sibling worklog scan so
  a landed external blocker makes the block stale instead of stranding the
  child forever.
- **Terminal children are never re-implemented** (skipped, reported).
- **Held children are never raced** — a child whose per-work-item lock is held
  by another live session is reported as `skipped-held` (with `held_by`) and no
  second session is started; the phase stops cleanly and can be re-run once the
  holder finishes.
- **In-progress by another agent** (no worktree) → skipped and reported,
  never clobbered. An in-progress child *we* started (worktree exists) is
  finished when its worktree has changes, or returned to the agent for
  implementation when it does not.
- **Completed children are never restarted** — a finished child joins
  `children_processed` and the loop moves on; already-completed siblings are
  never regressed.
- **Cycles fail fast** with a clear error (no infinite recursion).
- **Blocked children are re-validated, never honoured forever**
  (SA-0MVTUFL0U0000NV2) — a child whose `status` is `blocked` is never started
  while its block holds, and a stale block never strands it. Every run
  resolves the block against (a) the outbound `wl dep list` edges and (b) the
  ids on the child's explicit `Blocked by …` line, if present:
  - any non-terminal blocker (or an unresolvable cross-project id) ⇒ the child
    is classified `skip-blocked`, reported in `children_processed` with
    `action: "skip-blocked"` and its `blocking_ids`, listed in
    `blocked_children`, and **never started**;
  - every blocker terminal (`completed`/`done`/`in_review`/soft-deleted) ⇒
    the block is **stale**: the child becomes startable and the stale ids are
    reported in `stale_blocks` (plus a log line and a comment on the child —
    the phase never rewrites the child's `blocked` status, which is the
    lifecycle owner's decision);
  - no dependency edge and no parseable `Blocked by` line ⇒
    `unvalidated_blocks` and the child is held (fail closed; it never
    defaults to startable).

  Classification precedence is exactly `skip-terminal` → `skipped-held` →
  `skip-in-progress` → `skip-not-before` → `skip-blocked` → `implement`. A
  future `startOn` (run-not-before) is a scheduling hold: the child is
  reported in `not_before_children` with the instant, never started and never
  a `failed_child`, so a measurement window is not opened before its evidence
  exists (LP-0MWZO40DI00701SY; absent or unparseable `startOn` fails open). A
  child whose blocker is
  a same-project item outside the epic is unchanged: reported `blocked` with
  its `blocked_by` payload.
- **No premature parent advance** — if any non-terminal child remains
  (in-progress elsewhere or blocked), the parent is not advanced; the phase
  reports waiting instead.
- **Abort/failure** in a child resets THAT child to `open` (StatusLifecycle
  abort semantics) and stops the chain with a report of what completed and
  what failed; already-completed siblings are not regressed.
- **No orphaned `in_progress`** — a child start failure or abort leaves no
  in-progress state behind; re-run the parent phase after resolving the
  blocker to continue the chain.
- **Worktree placement guard** — a non-terminal child that wrote outside its
  own worktree fails closed. Non-excluded main-checkout dirt outside
  `.worklog/` is a violation **even when the worktree also holds work** (dirty
  files or commits ahead) — the tightened rule (parent SA-0MWRCSJK8000H9HA); a
  **registered, live sibling worktree** of the same repository is the second
  surface (SA-0MW5FIJNQ002Z24I). The worktree's own state only selects the
  message. The guard is invoked in both branches — an in-progress child whose
  worktree holds work, and one whose worktree holds none — and
  `_resolve_child_baseline` resolves (and, for a never-spawned child, records)
  the baseline **before** the guard scans, so the baseline always applies.
  The phase fails closed with the offending surfaces (and does not advance the
  parent) instead of silently proceeding.
  A sibling only counts as a **live foreign surface**
  (`_is_live_foreign_surface`, WL-0MWQLHDOS006CAIH): stale debris — a tree
  outside the repository's worktree root, or one whose owning work item is
  terminal — is never evidence (see
  [stale worktree debris](#stale-worktree-debris-is-never-evidence-wl-0mwqlhdos006caih)),
  and neither is a sibling whose owning item holds a live child lock from a
  different session (a concurrent drive; MS-0MX65PZJN008S1BM — see
  [concurrent drives](#concurrent-drives-in-one-checkout-ms-0mx65pzjn008s1bm)),
  nor a sibling whose post-baseline churn proves another git session produced
  it — a commit subject-tagged for a different work item, or an in-progress
  rebase/merge (`_sibling_attribution_evidence`, AH-0MXSU0QKW0040NWP — see
  [concurrent foreign-worktree churn](#concurrent-foreign-worktree-churn-is-never-evidence-ah-0mxsu0qkw0040nwp)).
  A child whose last session died before producing any work is exempt: the
  driver's recorded spawn-failure evidence
  (`<worktree>/.worklog/spawn-failure.json`) makes the foreign dirt
  pre-existing and unrelated, so the child is reported startable again and
  the next `drive` re-spawns it (SA-0MWGZ8NWP009QD8G). Pre-existing ambient
  dirt is exempt too: a session baseline
  (`<worktree>/.worklog/session-baseline.json`) recorded before the child's
  session compares every foreign surface through the single baseline seam
  `_attributable_foreign_paths`, so only a post-baseline write fails closed
  (a never-spawned child gets an ambient baseline; see
  [ambient-dirt baselines](#ambient-dirt-baselines-sa-0mwl0xx88000e38k)).
- A parent with no children or all-terminal children behaves as today.

Worktree isolation per child is preserved: every child is implemented in
its own worktree created by `phase_start` (never the main checkout);
sequential children reuse/rotate the `.worklog/worktrees` machinery. The
parent itself gets no worktree.

- Write tests and code to meet ACs:
  - **Write tests first** (TDD preferred) — at least one test file before
    editing implementation code; minimal, focused changes.
  - External constraints prevent complete tests → harnesses/mocks/placeholders,
    documented; follow project style; comment on significant decisions.
  - Discovered additional work → `wl create "<title>" --deps discovered-from:<work-item-id> --json`
- Once all ACs are met: **build** (no errors); **validate via the [test skill](../../skill/test/SKILL.md) — the loop is scope-aware (SA-0MT6BYQHB008DOGC)**: `implement.py finish`'s test gate runs **full scope** on a gated `dev`/`main` push — the single suite execution for the finish, whose tree-bound verdict Step 3b reuses (SA-0MXP8JKL6006U6W8) — and **changed scope** otherwise (ungated parent branch or explicit bypass; fast iteration). The **pre-push hook enforces the full suite** (`--scope full`) on the push to `dev` (serving the finish gate's cached tree-bound verdict), and the **ship release gate** re-runs it on the merged dev→main tree (SA-0MVECQUGF0064U81). The suite execution delegates to the test skill's canonical `guarded_run_all` (the single source of truth for the outer live-repo guard, SA-0MUH1MJL6003767Q), so a green gate always implies the checkout was verified for mutation regardless of which entry point ran it. `run_tests.py` execution must go through the test-skill runner (`/skill:test`, `run_tests.py --scope full`): only the test-skill runner records runs in the per-repo test cache (keyed by git state + scope, 2h TTL) that the audit skill reads read-only via `query_cached()` to auto-verify execution-dependent ACs — an ad-hoc run (`npx vitest run`, `pytest`, …) is invisible to the audit, so the audit either auto-executes the suite itself on a cache miss (F3, SA-0MSTN5KRF0097TVP) or the operator attests with `--green-run HEAD` (it never hard-blocks — F4, SA-0MSTN8CWM003AAU9). If a gate reports full-suite failures: triage helper (`python3 $(skill_path triage)/scripts/check_or_create.py '{"test_name":"<name>", "stdout_excerpt":"...", "stack_trace":"...", "parent_work_item_id":"<this-work-item-id>"}'`); implement returned critical issues, re-run until green. Update docs (except `CHANGELOG.md`); summarize changes.

## Auto-implementing blocking work items (SA-0MX0JBRKG007ZJ8Z)

When an implement effort is asked to implement item X and X is blocked by a
non-terminal item B in the **same repository**, the orchestration implements B
first — recursively applying the same rule to B's own blockers — and then
resumes X, with no separate operator command. The behaviour is identical at
every entry point (plain leaf `implement.py start`, `implement.py parent`,
`implement.py drive`, including driven child sessions), because every entry
point inherits one shared, read-only engine: `auto_implement_eligible()` (the
eligibility gate) plus `build_auto_implement_plan()` (the recursion driver).

### Recursion rule

- **Depth-first, then inline resume (V5, parent AC1).** The target's live,
  non-terminal blockers are walked depth-first along dependency edges
  (blockers before dependants); the innermost eligible blocker is implemented
  **to a terminal stage** in the same invocation — plan gate when needed,
  `start` subprocess, then its own implementer session
  (`_complete_auto_blocker` → `_run_auto_blocker_session`, the drive transport)
  — and the walked item then resumes with **no separate operator command**.
  A leaf `start <target>` re-validates the outbound gate and claims/sets up the
  target in the same call; `implement.py parent` re-runs its pass so the held
  child starts (or the parent advances) in the same call.
- **Deterministic order.** Siblings are ordered by **dependency-edge order
  first** (the order the blockers are declared — `wl dep list` order, then the
  prose `Blocked by` ids), then **priority** (critical → high → medium → low),
  then creation time, then id (`_auto_blocker_order_key`). The declaration
  order is the primary key: a sibling declared first is walked first even when
  a later sibling has a higher priority; the remaining keys break ties and keep
  the order total, so the same effort replays identically.
- **Bounded.** The walk stops with a machine-readable limit error beyond
  `DEFAULT_MAX_AUTO_BLOCKER_DEPTH` (`max_depth`, default 8) and
  `DEFAULT_MAX_AUTO_BLOCKER_VISITS` (`max_visits`, default 32) — exceeding a
  bound is `blocked_auto_implement` (`max-depth` / `max-visits`), never a loop.
- **Cycle-safe.** A dependency cycle stops the walk with `cycle_detected` (the
  cycle path) and `blocked_auto_implement` reason `dependency-cycle`.
- **Ineligible blockers stop the walk.** A blocker that fails the eligibility
  gate — a scheduling hold, a producer-review flag, a soft-deleted item
  (`status: deleted` or `deletedBy` set), a cross-repo `Blocked by …` prose
  blocker, a Code Freeze, an unresolvable id — is never silently skipped: the
  walk stops with `blocked_auto_implement` (`id` + `reason`). Only a genuinely
  finished blocker (`completed`/`done`/`in_review`) is skipped, because it is
  no longer work to do. Cross-project **dependency edges** stay coordination
  notes (reported, never auto-implemented and never gating).
- **Plan gate.** A blocker whose `stage` is not `plan_complete` runs the plan
  skill first; a planning failure stops the recursion with a machine-readable
  `blocked_auto_implement` (`plan-failed`) rather than guessing.
- **Read-only engine.** `build_auto_implement_plan` never claims, creates a
  worktree or changes a status — it returns ordered decisions that the entry
  points execute through `StatusLifecycle`, the per-child lock and worktree
  isolation.

### Eligibility gate

A blocker is auto-implemented only when it is **eligible**
(`auto_implement_eligible`):

- **non-terminal** — not `completed`/`done`/`in_review`, and not soft-deleted;
- not flagged `needsProducerReview` (a producer-review hold);
- not held by a non-empty **assignee** belonging to another agent (a
  scheduling hold — the acting agent's own claim is not a hold);
- in the **same repository** as the target (same work-item id prefix;
  cross-project dependency edges are coordination notes, never
  auto-implemented, while cross-repo `Blocked by …` prose fails closed);
- permitted by the Code Freeze marker.

Anything undeterminable fails closed with a machine-readable reason. An
ineligible blocker is never a silent skip: the leaf report carries
`blocked_auto_implement` naming the blocker id and the reason, and
`parent`/`drive` fall back to the retained `skip-blocked` /
`blocked_children` vocabulary for it (see *Blocked-child re-validation* and
*Verdict rules* above).

### Machine-readable vocabulary

The `--json` reports of every entry point share the same result vocabulary:

| Token | Meaning |
|---|---|
| `auto_implemented` | The ordered list of blockers the recursion planned/started, each with its `outcome` (`started` / `planned` / `pending` / `failed`), `action`, `stage` and `planned` flag. |
| `blocked_auto_implement` | The blocker that stopped the recursion (`id`, `reason`, `detail`) or `null` when the walk completed. |
| `cycle_detected` | The dependency cycle that stopped the walk (`cycle` id list, `path` string) or `null`. |
| `resumed_item` | The originally-attempted item the effort resumes once the blocker is terminal (`resumed_child` mirrors it in the parent/drive reports). |
| `opt_out` | `true` when the `IMPLEMENT_NO_AUTO_BLOCKERS` opt-out disabled the feature for this plan. |

Entry-point specifics:

- **Leaf (`phase_start`).** A blocked leaf whose same-repo blocker is eligible
  implements the innermost blocker through the standard per-item workflow
  (plan subprocess for a non-`plan_complete` blocker, then the `start`
  subprocess — claim, per-child lock, worktree — then its implementer session
  to a terminal stage), re-validates the outbound gate against the live store
  and resumes the target in the **same invocation**: the target is claimed and
  its worktree created, and the report carries `auto_implemented` (the
  completed blocker entries) beside `resumed_item` (the target). The loop
  repeats for the next eligible blocker, bounded by `max_visits`. A failed
  blocker start aborts with `blocked_auto_implement` (`start-failed`), and a
  failed or non-terminal blocker session with `session-failed` /
  `blocker-not-terminal`; both release any claim.
- **Parent (`phase_parent`).** A child held by an eligible blocker **outside**
  the parent's child set has that blocker implemented to a terminal stage
  depth-first and then re-runs the parent pass against the live store in the
  same invocation, so the held child is started (or the parent advances) with
  no second `implement.py parent` call; the report carries the completed
  blocker in `auto_implemented`, `resumed_item` / `resumed_child` naming the
  child, and the recursion is bounded by `max_visits` (`_auto_resume_depth`).
  A hard stop (cycle, bound, `plan-failed`, `start-failed`, `session-failed`,
  `blocker-not-terminal`) aborts the parent effort with the blocker id and
  reason, while an ineligible blocker keeps the existing `skip-blocked` /
  `blocked` vocabulary and lets other startable siblings proceed. In-chain
  blockers keep the normal parent dependency ordering untouched.
- **Drive (`phase_drive`).** The parent pass run by drive completes the
  eligible blocker inline (above), so drive spawns the resumed child as
  `next_child`; the parent report's `auto_implemented` / `blocked_auto_implement`
  / `resumed_item` fields are forwarded into the drive report. The pre-spawn
  re-validation (`_revalidate_child_startable`, with `auto_implement_owner`
  set) still re-confirms the eligibility ruling at the last possible moment for
  an auto-implemented blocker handed to it — a hold or claim conflict stops the
  spawn with action `blocked-auto-implement` and the machine-readable reason
  (`eligibility`), so a stale parent report can never burn a session slot on an
  ineligible blocker.

### `blocked_auto_implement` reasons

| `reason` | Meaning |
|----------|---------|
| `terminal` | The blocker's status is already terminal — nothing to implement. |
| `deleted` | The blocker is soft-deleted. |
| `needs-producer-review` | The blocker carries a producer-review hold. |
| `assignee-hold` | The blocker is held by another agent's assignee (a scheduling hold). |
| `cross-repository` | The blocker's project differs from the target's — a coordination note, not auto-implemented work. |
| `unknown-repository` | The repository cannot be determined from the work-item id prefixes. |
| `code-freeze` | The Code Freeze marker is active. |
| `unresolved` | The blocker could not be resolved (or its id does not match). |
| `dependency-cycle` | A dependency cycle was detected (`cycle_detected` carries the path). |
| `max-depth` | The recursion exceeded the `max_depth` bound. |
| `max-visits` | The walk exceeded the `max_visits` bound. |
| `plan-failed` | The plan gate failed for the blocker — planning is reported, never guessed. |
| `start-failed` | The blocker's `start` subprocess failed — the effort aborts and the claim is released. |
| `session-failed` | The blocker's implementer session failed (or reported `blocked`) and the blocker never reached a terminal stage — the effort aborts and the claim is released. |
| `blocker-not-terminal` | The blocker's session returned but the blocker is still not terminal — fail closed, the effort aborts and the claim is released. |

### Provenance and claim safety

Each auto-implemented blocker records provenance: the originally-attempted
item gets a worklog comment linking the blocker id and its outcome, and the
blocker itself carries the normal implementation artefacts (session-id
comment, commit hash, stage/status transitions). The original blocking edge is
re-validated after the blocker reaches a terminal stage. The assignee release
invariant holds for every auto-started blocker on every terminal outcome,
including abort and failure — a failed auto-implemented blocker aborts the
parent effort instead of continuing, and no orphaned claim is ever left
behind.

### Opt-out (`IMPLEMENT_NO_AUTO_BLOCKERS`)

Set `IMPLEMENT_NO_AUTO_BLOCKERS=1` (truthy values: `1`, `true`, `yes`, `on`)
to disable the feature everywhere. The variable is read once per plan and
applied to the whole plan, so every entry point inherits the same decision;
the plan reports `opt_out: true` and the manual `skip-blocked` sequencing is
retained unchanged. The existing `skip-blocked` / `blocked_children` vocabulary
in this document therefore always applies to **ineligible blockers** (and to
the opt-out), never to blockers the engine could have auto-implemented.

### Relocated: Step 9 — Commit, Push to dev and mark in_review

> **Ordering contract (SA-0MVXUSK02003ZMDN).** `finish` returns only when the
> run is **fully complete**: it performs the read-only post-push verification,
> the completion comment and (unless deferred) the worktree removal *before*
> the terminal write, and the terminal `completed`/`in_review` write plus the
> assignee release are its **last lifecycle action** (design A,
> SA-0MVXUSED6008J04R). The item stays `in_progress` with the assignee held
> for that whole window, so the herdr downtime dispatcher can never dispatch
> an audit that races a still-running implement run. Do **not** perform a
> lifecycle-relevant step after `finish` returns; only the non-lifecycle
> worktree cleanup and the end-of-session report remain. Full contract:
> [docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#finalisation-ordering-and-the-audit-dispatch-hold-sa-0mvxusk02003zmdn).

- **Plain leaf flow — run the finish with the deferral flag:**

  ```bash
  python3 $(skill_path implement)/scripts/implement.py finish <work-item-id> --keep-worktree
  ```

  `--keep-worktree` (or `IMPLEMENT_KEEP_WORKTREE=1`) defers `finish`'s own
  worktree removal, so the worktree — this session's cwd — survives for the
  end-of-session report (the completion comment and the post-push
  verification already ran inside `finish`, before the terminal write).
  The session then removes it itself with `implement.py cleanup <work-item-id>`
  as its **last** bash command (see
  [Worktree removal ownership](#worktree-removal-ownership-sa-0mvte8xaj002iudr)
  below and the [final cleanup step](#final-cleanup-step-remove-the-retained-worktree-plain-leaf-sessions)
  at the end of this file). Driven child sessions never pass the flag:
  `IMPLEMENT_DRIVE_ACTIVE=1` defers automatically and `implement.py drive`
  removes the tree after the session exits. `finish` itself builds, tests,
  commits, pushes to `dev`, runs the read-only post-push verification and
  marks the item `in_review`; the manual steps below are the reference for
  what it does, in the order it does them.
- Follow the mandatory build → test → commit order before committing.
- **Add the `## Impact` sentence before finishing.** The description of a newly completed item must carry an `## Impact` section: one sentence describing the user-experience impact — what a user can now do, see, or stop worrying about — phrased for a non-technical reader, not as a technical summary of what was built. `finish` advances the item to `in_review`, so write the sentence before running it. Standup reports quote it verbatim. The convention, together with the intentional no-retrofit rule for already-completed items, is stated in `AGENTS_GLOBAL.md`.
- **Do NOT create a Pull Request to `main`** — work is integrated into `dev`; the `dev`→`main` promotion is handled by the release process.
- Push the feature branch into `dev` via the ship skill (`pushToDev()` from `$(skill_path ship)/scripts/ship.js`, preferred) or `git push origin HEAD:refs/heads/dev`. `dev` is **not** protected; only `main`, `master`, `HEAD` are blocked.

  > **Pushing from a worktree:** the repo's pre-push hook runs `wl sync`, which
  > refuses to run from a worktree (worktrees have no local `.worklog`; the
  > data lives in the main checkout). First run `wl sync` from the main
  > checkout, then push from the worktree with the hook's documented bypass:
  > `WORKLOG_SKIP_PRE_PUSH=1 git push origin HEAD:refs/heads/dev`. Nothing is
  > lost by skipping the sync at push time — the main checkout syncs the data
  > on its own pushes.

  > **The dev push runs from the worktree (SA-0MVTFMB7K002Y1F3).** `finish`
  > launches `git push` from the **worktree that holds the pushed commit**, on
  > the first attempt and the non-fast-forward retry, so the pre-push
  > full-suite gate resolves its project root with
  > `git rev-parse --show-toplevel` in the pushed tree — the main checkout's
  > working tree is never the gate's subject. A pre-push subject guard **fails
  > closed** (`PushSubjectMismatchError`, naming the commit, branch, worktree
  > and actual `HEAD`) when the worktree cannot hold the pushed commit, instead
  > of pushing from a checkout holding a different commit. On success the hook's
  > `stderr` is logged and one
  > `dev-push gate evidence: root=… head=… pushed=… full-suite=<cached|executed|no-evidence>`
  > line is emitted (also in `report["steps"]["push"]["gate_evidence"]`); the
  > hook's `mirror_suite_cache` copies the worktree's cache entries into the
  > main checkout's `.worklog/cache` so the pushed commit's green full-suite
  > entry stays visible to post-push verification and the audit (a no-op for
  > linked worktrees since the namespaces were unified,
  > SA-0MVEJIRZ60017H4V). The mirroring
  > is behaviour of the **canonical pre-push hook template** shipped by the
  > `worklog` package (`PRE_PUSH_HOOK_CONTENT`, emitted by `wl init` and kept
  > current by `wl doctor upgrade`) — not a repository-local patch, so
  > `wl doctor upgrade --dry-run` reports `pending: []` and `--confirm` never
  > replaces the capability.

  > **The gate's subject is the pushed commit (SA-0MVTRBT50005DUEH).**
  > `.githooks/pre-push` forwards git's `<local_sha>` as
  > `run_tests.py --gate-commit <sha>`; the runner resolves a checkout whose
  > `HEAD` is that commit with **no dirty paths** (the push cwd when it
  > qualifies — the normal `finish` path — else any clean
  > `git worktree list` checkout), runs/caches the full suite there, and
  > **refuses the push** (exit 2, naming the commit and `TEST_SCOPE_SKIP=1`)
  > when no clean checkout holds it. So "the dev push succeeded" means the
  > full suite ran against what landed: a green `scope: full` cache entry for
  > any other state (the main checkout's `HEAD` plus its dirty `.worklog/`
  > churn, or another commit) cannot satisfy the gate. The runner emits
  > `run_tests: gate-subject` / `gate-root` / `gate-verdict` lines on stderr
  > (echoed by the hook) naming the validated checkout, its `git_state`,
  > `fingerprint_kind` and executed-vs-cached; the hook mirrors the entry from
  > the checkout actually gated, not merely from the push cwd.

- **Post-push local parent sync (SA-0MUGX1DIT000M7S1).** `implement.py finish`
  fast-forwards the main checkout's **local parent branch** (`dev`) to the
  pushed tip *after* a successful push, so the next `implement.py parent` /
  `start` forks the following child worktree from an up-to-date base instead
  of a stale one. The sync itself is **safe-skip**: it performs a `git fetch
  origin dev` followed by a `--ff-only` merge (when `dev` is checked out) or a
  non-checked-out ref fetch (`git fetch origin dev:dev`) — it never
  force-updates and never loses local commits. It is skipped (with a logged
  warning, and without failing the already-successful finish) when the main
  checkout is dirty, the remote is unreachable, or the local parent branch has
  diverged. `implement.py start` also refreshes the parent branch before
  `git worktree add`, so children never start from a stale base even when
  another actor pushed concurrently.

  That whole window — commit → local `dev` fast-forward → push → worktree
  removal → sync — is serialised by a **per-repository finish lock**, the
  advance only ever moves with `git merge --ff-only` and is **restored to
  `origin/dev` when the push fails**, and the push is followed by an
  **ancestry assertion** that fails closed when the commit never reached
  `origin/dev` (SA-0MVPZG3IQ009IJMO, SA-0MVPZG7A0000N66U). When any of them
  refuses, the worktree and branch are retained and the item stays `open` —
  see [Finish lock, verified sync and refusal
  recovery](#finish-lock-verified-sync-and-refusal-recovery) for the state
  left behind and the exact recovery commands.
- **Worktree removal ownership (SA-0MVTE8XAJ002IUDR).** After pushing, the
  worktree removal is owned by exactly one actor, decided by context — **no
  instruction ever tells a session to remove the worktree it is standing
  in**. Who removes the tree, by flow:

  - **Plain leaf flow** — the session removes its own tree with
    `implement.py cleanup <work-item-id>` as its **last** bash command (see
    the [final cleanup step](#final-cleanup-step-remove-the-retained-worktree-plain-leaf-sessions)
    below), after the end-of-session report. After that command no bash works
    in the session (the cwd is gone by design).
  - **Driven child session** (`IMPLEMENT_DRIVE_ACTIVE=1`) — **do not remove
    your own worktree:** `implement.py drive` removes it once this session
    has exited (terminal child, clean tree only, SA-0MVTE8XAJ002IUDR).
  - **Parent/parent-phase flow** — `phase_parent` finishes each child in its
    own subprocess and removes that child's worktree there; no session-level
    cleanup applies and the parent's session never holds a child's cwd.
  - **Plain leaf without the flag (default)** — `finish` removes the tree
    immediately after a successful dev push (unchanged).

  **Use `implement.py cleanup <id>`, not a raw `git worktree remove`**
  (SA-0MVTHIZE0007EAKZ). The action is the reviewed removal path: it refuses
  the main checkout and any directory that is not a linked worktree, retains
  a dirty tree (uncommitted work is never discarded), refuses a
  non-terminal item, and reports `removed` / `already_absent` /
  `retained_*` in JSON (`--json`) or human lines. Re-running it is
  harmless (an already-absent tree is a reported no-op success).

  ```bash
  python3 $(skill_path implement)/scripts/implement.py cleanup <work-item-id> --json
  ```

  `finish` records the deferral in `report["steps"]["worktree_removal"]`
  (`deferred`, `reason`, `worktree_path`) and names the retained path and
  the exact cleanup follow-up (`steps.worktree_cleanup.command`) in its
  completion comment. See
  [docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#worktree-removal-ownership-sa-0mvte8xaj002iudr)
  and [docs/dev/worktree-isolation.md](../../docs/dev/worktree-isolation.md#worktree-removal-ownership).

  > **Why rebuild?** `dist/` is gitignored; `git pull` does not update it. See [[concepts/git-worktree-best-practices-for-agent-workflows]].
- **The completion comment is posted by `finish` before the terminal write**
  (commit hash, branch, verdict provenance, retained tree), so no separate
  post-`finish` comment is required. A manual comment added after `finish`
  returns bumps `updatedAt` on an already-audit-ready item and can invalidate
  a fresh audit's freshness window — avoid it; if you must record context, do
  so before the audit is persisted.

  > **Ordering vs. audit persistence (SA-0MTHC710X003ORZM):** when closing an audited work item, do NOT add a post-audit comment *after* the audit has been persisted (`wl audit-set` / `persist_audit.py`). A `wl comment add` bumps `workItem.updatedAt` (via `touchWorkItemUpdatedAt()`); if that bump falls after `auditedAt` it can invalidate the runner's 60 s freshness gate and the TUI shows a stale icon (⏳) on a passed audit. Record any audit-result commentary **before** calling `persist_audit.py`, or rely on the persisted audit report itself as the record — the runner's `_apply_terminal_lifecycle` plus the audit skill's Persistence Procedure ordering contract already cover this (see the audit skill docs and `$(skill_path audit)/scripts/audit_runner.py:_check_audit_freshness` / `persist_audit.py:_run_audit_text_update`).
- Close your response with: `<work-item-id>: <concise-summary>\n\nWork committed to dev`

  > **Parent/epic items already advanced at Step 6.1:** skip the status update.
  > **Manual (leaf items, or parents not yet advanced):** mark `in_review` (do **NOT** close): `StatusLifecycle.update_status(<work-item-id>, "completed", stage="in_review")`. `finish` already performs this terminal write as its last lifecycle action, so run it manually only when `finish` was not used — never as a step *after* `finish` returns.

  > The item stays `in_review` until release promotes `dev` to `main` (see `../ship/SKILL.md`).

- **Read-only post-push verification (inside `finish`, before the terminal
  write — SA-0MVXUSK02003ZMDN):** `finish` verifies, WITHOUT executing a
  suite, that the full suite is green at the exact pushed commit. The dev-push
  pre-push hook ran it moments ago (full suite, `--scope full`) and cached it;
  the verification resolves the cache entry for the pushed tree
  (SA-0MVECQUGF0064U81). `green` or `not_applicable` permits the terminal
  write; `red` or `missing` **refuses** it — `finish` releases the item to
  `open`, retains (never reverts) the pushed commit, records the refusal on
  the work item and routes the failure to triage (SA-0MVXUSJ2P009T97H AC4).
  The session does **not** run this check again after `finish` returns.

  - **Tree-keyed lookup (SA-0MWAXC5TD00461FN).** The dev-push gate binds its
    verdict to the pushed commit's tree SHA with `fingerprint_kind="tree"`
    (SA-0MW7C6BMZ00931JG). The verification derives that same tree
    (`git rev-parse <commit>^{tree}`), queries the tree-keyed entry through
    `query_cached(..., fingerprint=<tree>, fingerprint_kind="tree")` in the
    pushed-commit checkout and then the main checkout's mirrored cache, and
    only falls back to the historical loose `HEAD`+dirty query (for legacy
    entries) on a tree miss. Querying the loose fingerprint alone can never
    see the gate's tree entry, so it would report a false `missing` on every
    successful push and auto-file a spurious
    `[test-failure] post-push full-suite verification` item.

  - **Command-closure reuse past the TTL (SA-0MXT66PDA001PCFU).** When a
    lost-push-race retry gate serves fast commands from the per-command
    input-closure cache, the tree-keyed mirrors keep the original
    `completed_at`; a long re-gate plus verification can therefore expire them
    while the closure proof remains valid. Verification reads an expired green
    entry stamped `verdict_origin="command_closure_reuse"` through
    `query_cached(..., allow_expired_closure_reuse=True)` and accepts it only
    after `command_closure_reuse_refusal()` proves the closure digest
    recomputed for the pushed tree still equals the recorded
    `command_closure`. Closure mismatch, unresolvable closure, a red verdict,
    or an expired direct tree/change-set entry with no closure proof still
    refuses (`missing`/`red`, fail closed). The re-validated provenance
    (`verdict_origin`, `measured_tree`, `command_closure`, `completed_at`) is
    recorded on the verification entry; `lookup()`/`query_cached()` keep their
    default expiry behaviour for every other consumer.

  - **Gate command-list authority (RISE-0MXZN8I2D00025J1).** The checked
    command list resolves from the dev-push gate's own authority: the gate
    records the full-suite command list it resolved, tree-keyed on the pushed
    commit's tree (and cache-served gate runs record it too), and verification
    checks exactly that list via `_resolve_gate_command_record` /
    `query_gate_command_list`. A repository pinned to a pytest-only full
    profile (`suiteCommands`) therefore verifies `green` on the commands the
    gate actually ran instead of refusing for entries a divergent
    re-resolution invented. Fail-closed is preserved: a recorded or resolved
    command without a valid tree- or change-set-keyed entry still yields
    `missing`, an **expired** recording yields `missing` (it is never
    silently replaced by a re-resolution), an absent recording keeps the
    historical resolution, and the read-only contract is unchanged (nothing
    executes). The verdict vocabulary (`green` / `red` / `missing` /
    `not_applicable`) is unchanged.

  - **No moving-checkout execution (WL-0MVSPZ1FH000RWET).** Verification is
    purely read-only: the verdict comes from the per-repo cache, so a sibling
    `finish` fast-forwarding the main checkout's `dev` mid-run can never swap
    files under a suite and produce phantom failures. Whenever a full suite
    *does* execute — the audit skill's F3 cache-miss auto-execution — it runs
    in a fresh **detached** worktree pinned at `origin/dev`
    (`_create_execution_worktree` → `ctx.execution_root`), not in the audited
    main checkout. Because a linked worktree resolves the main checkout's
    cache directly (SA-0MVEJIRZ60017H4V), the run's entries land in
    `.worklog/cache` without a graft; `mirror_cache_entries` is kept as a
    no-op safety net for that path (it never overwrites an existing entry).
    entry). A run that observes its checkout move mid-execution is quarantined
    (`state_changed_during_run`, exit `75`) and is never triaged into a
    `test-failure` item. See
    [worktree isolation — the mid-run fast-forward race](worktree-isolation.md#the-mid-run-fast-forward-race-full-suite-verification).

  - **If `finish` refused on the verification**, generate the evidence through
    the test skill and re-run `finish` (idempotent — the no-diff path
    converges):
    `python3 $(skill_path test)/scripts/run_tests.py --scope full` then
    `python3 $(skill_path implement)/scripts/implement.py finish <work-item-id>`.
  - A genuinely failing suite → triage helper:
    `python3 $(skill_path triage)/scripts/check_or_create.py
    '{"test_name":"<name>", "stdout_excerpt":"...", "stack_trace":"...",
    "parent_work_item_id":"<this-work-item-id>"}'` → fix → re-run `finish`.
  - **Parent/epic runs:** parent/epic items are validated per child at each
    child's Step 9; the parent itself is covered by the per-child test runs
    at Step 6.1.

### Relocated: Finish lock, verified sync and refusal recovery

Finish lock, verified sync and refusal recovery
-----------------------------------------------

`finish`'s main-checkout critical section — commit → local `dev` fast-forward
→ push → ancestry assertion → read-only post-push verification → worktree
removal → post-push parent-branch sync → completion comment → terminal write —
is serialised by a
**per-repository exclusive advisory lock**
(`<main-checkout>/.worklog/locks/main-checkout.lock`,
`$(skill_path shared)/repo_lock.py`). `start`'s pre-worktree parent-branch refresh
takes the same lock (`_sync_parent_branch_locked`), so two runs can never
interleave moves of the shared local `dev` ref — the 2026-10-25 shape where
finish A's commit became reachable only from its feature branch while both
runs reported success.

- **One bounded internal wait, never a retry loop.** A second `finish` waits
  **inside the call** for the lock (default **900 s / 15 min**,
  `IMPLEMENT_FINISH_LOCK_TIMEOUT`; `0` = fail fast). While waiting it reports
  the lock path and the **current holder** (work item, pid, start time, repo,
  host) as progress — immediately on contention, then a heartbeat at most every
  30 s — and proceeds automatically the moment the holder releases. Only when
  the bound expires does it refuse, with the lock path, the holder and the
  recovery step. Run `finish` **once**: do not script `for attempt …;
  finish; wait_for_job.py` retry loops around it. `start` waits at most
  `IMPLEMENT_START_LOCK_TIMEOUT` (default 30 s) and then **skips** the refresh
  fail-open (`reason: "lock_held"`) — a start is never blocked by a finish.
  An indefinite wait is rejected outright, so no code path blocks forever; a
  `SIGINT`/`SIGTERM` during the wait releases the child lock, resets the claim
  and exits cleanly without leaving an orphaned lock.
- **The full suite runs before the lock.** The dev-push hook executes the
  `--scope full` gate while the pusher holds this lock, so `finish` resolves
  the gate's tree-keyed verdict for the would-be-commit tree *before*
  acquiring it (`resolve_prelock_full_suite_verdict` → `run_tests(...
  scope="full", fingerprint=<tree>)`, SA-0MWFJS3820032YB4): the push then
  serves the cached verdict and the lock covers only commit → fast-forward →
  push → ancestry assertion. A red verdict aborts before the lock; the hook's
  own tree binding still decides what the pushed commit may be.
- **Crash-safe.** Ownership is the kernel's `flock`, released when the holder
  dies — `SIGKILL`, an exception or a hard crash included. The metadata in the
  lock file is for the refusal message only and never decides ownership, so a
  **stale lock file cannot block a later finish**.
- **Verified fast-forward — deferred until after the push succeeds.**
  Local `dev` only ever advances with `git merge
  --ff-only` (its history is never rewritten) and the pre-advance tip is
  recorded. The advance runs **only after** `git push` reports success
  (WL-0MWFKDH78002T2CR AC1): while the push is in flight, finish's Step-5
  record is a `method: deferred` marker and local `dev` is never touched, so
  a concurrent `start` can never fork a worktree from an unpushed commit.
  When, post-push, local `dev` moved since the worktree base, the commit is
  not based on the current `origin/dev`, the fetch fails or the checkout
  cannot switch, the helper **refuses loudly** (`local_dev_diverged`,
  `commit_not_based_on_remote_tip`, `fetch_failed`, `checkout_failed`)
  instead of silently skipping — so an unsafe advance is never taken and the
  refusal is reported rather than swallowed. `start` independently forks from
  `refs/remotes/origin/dev` whenever the local `dev` is not that known pushed
  tip (`_resolve_start_base`), so the worktree base is never an unpushed commit.
- **Nothing to reverse on a failed push.** Because the advance is deferred
  until after the push succeeds, a failed/refused push finds nothing to undo:
  `_restore_local_dev_after_failed_push` reports `no_advance_to_undo` and
  local `dev` is **provably unchanged** from its pre-finish value — there is
  no write-then-restore window. The conservative restore machinery is
  retained as the failure-path record surface and safety net: it targets
  `refs/remotes/origin/dev`, undoes only finish's **own** advance (when the
  branch moved since, `branch_moved_since_advance`, another actor owns that
  move and nothing is touched), uses `git reset --merge` when `dev` is checked
  out (uncommitted work in the shared checkout survives; an overlapping local
  modification is reported, never clobbered — `reset --hard` is never used),
  otherwise an atomic compare-and-swap `git update-ref`. An unpushed commit is
  therefore never left as the next worktree's base.
- **Ancestry assertion (fails closed).** After a successful push, `finish`
  resolves the commit to its full hash and requires `git merge-base
  --is-ancestor <commit> refs/remotes/origin/dev`. A commit that did not land —
  including the rebased replacement hash produced by non-fast-forward recovery
  — raises `AncestryAssertionError`, so `finish` can never report success for
  an orphaned commit.
- **Observability.** `report["steps"]["main_checkout_lock"]`,
  `["local_dev_fast_forward"]`, `["local_dev_restore"]` and
  `["ancestry_assertion"]` record each decision. Full contract:
  [docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#verified-reversible-local-dev-sync-and-post-push-ancestry-assertion-sa-0mvpzg7a0000n66u).

### When `finish` refuses

**Per-child lock held by a duplicate finish.** Nothing changed: a contender
for the same item that cannot take the per-child lock returns
`action: "skipped-held"` with the holder and the remedy, and runs no build,
gate, pre-lock verdict, commit or push (see
[Finish holds the per-child lock](#finish-holds-the-per-child-lock-sa-0mx4sk5l9009ywbs)).
Read the holder from `report["held_by"]`, `report["lock_path"]` or
`<worklog>/locks/child-<id>.lock`; a dead holder's pid is reclaimed
automatically (and surfaced in `steps.child_lock.reclaimed`). Re-run `finish`
once the live holder finishes — never start a second writer.

**Lock refused.** Nothing changed: the checkout, the work item and the branch
are untouched (no status write, no comment). Read the holder from the refusal
message, `report["steps"]["main_checkout_lock"]`, or
`<main-checkout>/.worklog/locks/main-checkout.lock`, and check it is alive
(`ps -p <pid>`). A dead holder's lock file does not block you: re-run `finish`
(or `start`) — there is nothing to clean up.

**A transient transport/auth failure (SA-0MW22SEMV00230O5 AC1).** `finish`
retries it automatically on a bounded budget with backoff and only refuses
when the budget is spent — and even then it says so plainly: the push step
reports `reason: transport` (infrastructure), never a bare "push failed" and
never the misleading "commit is local and can be pushed manually" hint (an
auth refusal means the connection never completed; nothing was rejected).
Re-running `finish` retries the same way — no manual work needed.

**A non-fast-forward rejection (AC2).** `finish` rebases onto `origin/dev`
and re-attempts within the bounded budget; only a dev that *keeps* advancing
past the budget refuses (the push step records `retries`/`budget`), and a
rebase conflict stops with an actionable message. A repeated advance never
aborts as `subject_mismatch` — the rebased commit hash propagates to the next
round (see
[Bounded leaf push loop](#bounded-leaf-push-loop-already-landed-short-circuit-and-push-outcomes-sa-0mw22semv00230o5-ac2ac3ac4ac5ac6ac7)).
The recovery is otherwise manual only in the exhausted/conflicted case:

```bash
cd <retained worktree>
git fetch origin dev
git rebase origin/dev          # resolve conflicts if dev advanced
git push origin HEAD:refs/heads/dev
python3 $(skill_path implement)/scripts/implement.py finish <work-item-id>
```

**The commit already landed (`already_pushed`, AC3/AC5).** If the commit is
remote-verified (fetch first — never a stale remote-tracking ref) to already
be an ancestor of `origin/dev`, `finish` treats the push as satisfied, skips
the re-push and proceeds straight to the terminal transition — so an item
whose commit landed in an earlier run is completed by a plain re-run, and a
transport failure can never take a landed item back to `open`. The tree-keyed
full-suite cache evidence for that already-landed tree is classified green /
missing / red (see *Already-pushed re-run* above): a green verdict converges
silently, a missing verdict converges with a recorded notice in the commit
step, the report and the completion comment (the dev-push gate ran when the
commit landed; the audit re-verifies, F3), and a *red* cached verdict for the
commit's exact tree still refuses (`push_landed_but_unverified` /
`no_commit_no_signal`, no terminal write, no re-push).

**Ancestry assertion refused.** The worktree and the feature branch are
**retained**, the work item stays `open` (never `in_review`), and a comment
records the commit, the target ref, the reason, the branch and the worktree
path. The commit is complete and already published on its feature branch —
only its arrival on `origin/dev` failed (recorded `push_landed_but_unverified`
when the push claimed success but ancestry could not be proven). Publish it,
then re-run `finish`.

```bash
cd <retained worktree>
git fetch origin dev
git rebase origin/dev          # resolve conflicts if dev advanced
git push origin HEAD:refs/heads/dev
python3 $(skill_path implement)/scripts/implement.py finish <work-item-id>
```

If the push is rejected again, another commit landed in the meantime: rebase
and retry once more. Re-running `finish` on the retained worktree is
idempotent — it re-verifies commit → ancestry → status and marks the item
`in_review`.

**When a manual merge is needed.** Only in two cases. First, when the rebase
conflicts: resolve them, commit, push, and re-run `finish`. Second, when the
post-push fast-forward reports `local_dev_diverged` because the **main
checkout's local `dev` carries commits `origin/dev` does not have** (the
defect family of WL-0MWFKDH78002T2CR — a concurrent `start` now forks from
`refs/remotes/origin/dev` rather than branch from such a `dev` via
`_resolve_start_base`, and `finish` never advances an unpushed commit):

```bash
git -C <main-checkout> log --oneline origin/dev..dev   # what is local-only
```

those commits are someone's unpublished work, so `finish` neither discards nor
merges them for you. If they are intended, publish them (push `dev`, or merge
them into `origin/dev`) and re-run `finish`; if they are stale, restore local
`dev` deliberately with `git -C <main-checkout> reset --merge origin/dev` —
`--merge`, never `--hard`, because the shared checkout may hold uncommitted
work from another session. `finish` never advanced its **own** local `dev`
before the push (the advance is deferred until after push success), so this is
the residual case of a pre-existing local
divergence.

**Runtime copy.** These behaviours live in the installed skill copy
(`~/.pi/agent/skills/`). The fix takes effect in subsequent sessions **only
after** `scripts/install_pi.sh` has refreshed the runtime skill copy, so re-run
it after pulling a change to the implement skill — then later sessions run the
fixed `implement.py` and read the updated skill text.

### Relocated: Pre-push blocking check

Pre-push blocking check
-----------------------

The dev-push pre-push hook enforces the full suite **deterministically** at
push time — a push to `dev`/`main` with a red full tree is refused (see
`.githooks/pre-push`). You therefore do **not** pre-run the full suite during
implementation: `implement.py finish`'s test gate is the development-time gate
(`scope="full"` on a gated dev/main push — the single execution for the
finish, reused by Step 3b — and `scope="changed"` otherwise), and the full
suite is enforced at the push (integration) (SA-0MVECQUGF0064U81,
SA-0MXP8JKL6006U6W8). If the hook reports failures on your push: (1) create
a critical `test-failure` work item with
`python3 $(skill_path triage)/scripts/check_or_create.py
'{"test_name":"<name>", "stdout_excerpt":"...", "stack_trace":"...",
"parent_work_item_id":"<this-work-item-id>"}'`; (2) fix the failures in the
worktree; (3) re-run `implement.py finish` until the push succeeds.

## Cross-repo delivery checkout and code-root resolution

`implement.py start`, `parent` and `drive` resolve the item's delivery
repository **before** creating a worktree or branch or spawning a session
(`phase_start` Step 6.02, after fetching the work item and before the dirty-tree
gate; `_resolve_code_root_for_item` in `phase_parent`/`phase_drive` for every
child). Resolution lives in the shared reader `skill/shared/code_root.py`;
there is no second parser.

**Option and environment.** `--code-root <path>` is accepted by `start`,
`parent` and `drive` (and accepted by `confinement-check` consumers through the
exported environment). `IMPLEMENT_CODE_ROOT` is the environment form; both are
documented in the module help. Driven children receive `--code-root <path>` in
their argv and `IMPLEMENT_CODE_ROOT` in their environment, alongside
`IMPLEMENT_WORKTREE_PATH` (the worktree under the code root), so descendant
phases and `confinement-check` resolve the same checkout without re-parsing the
declaration.

**Resolution steps (shared reader).**

1. Explicit `--code-root <path>` (non-empty) — validated.
2. Else non-empty `IMPLEMENT_CODE_ROOT` — validated.
3. Else the item description's `## Code Root` declaration (or `**Code Root:**`
   form; exactly one path) — validated.
4. Else the **worklog checkout** — normalised by implement to its main checkout
   root even when `start` is resumed from inside a linked worktree.

Empty values fall through to the next rung; a non-empty unusable value is
**rejected** with a named reason and never downgraded to a fallback. The
reader returns `{code_root, source, error, reason}` where `source` is `flag`,
`environment`, `declaration` or `worklog-checkout`. Validation requires an
absolute path that exists, is a directory and is a git working-tree root
(`git -C <path> rev-parse --show-toplevel` resolves to the path itself).

**Undeclared cross-repo detection.** Only when resolution falls through to
`worklog-checkout`: if the description has a `## Key Files` section and none of
its paths exist in the worklog checkout, resolution fails with reason
`key_files_absent_from_worklog_checkout` and records `missing_key_files`. An
item with no `## Key Files` section, or whose Key Files exist in the worklog
checkout, is unchanged. The code root is never auto-derived (no sibling scan,
no Key-Files guessing); derivation is tracked by `WL-0MXWTXN3P0021E6S`.

**Successful start report keys.** `report["code_root"]` is the resolved
absolute root, `report["code_root_source"]` is the source vocabulary above,
and `report["code_root_flag"]` is present when the flag was supplied. The
worktree is created at `<code-root>/.worklog/worktrees/wl-<id>-<slug>` and
`.implement_state.json` records that root as `repo_root` — the *delivering*
repository's main checkout, which `finish`'s dev fast-forward, push,
parent-branch sync and worktree removal all act on. No confinement, placement
or removal gate is relaxed.

**Refusal verdict and report shape.** On an unresolvable delivery root
`_refuse_cross_repo` sets:

```json
{
  "success": false,
  "message": "Cross-repo refusal for <id>: cannot resolve the delivery repository (reason=<reason>). Declared code root: <declared>. Key Files absent from the worklog checkout <worklog checkout>: <missing>. Remedy: declare the delivering checkout in the work item's `## Code Root` section, or pass `--code-root <path>` (or set IMPLEMENT_CODE_ROOT) to the absolute path of the git working-tree root that holds the item's Key Files, then re-run.",
  "cross_repo_refusal": {
    "reason": "<named reason>",
    "work_item_id": "<id>",
    "declared": "<--code-root <value> | IMPLEMENT_CODE_ROOT=<value> | ## Code Root <declare> | absent (no ## Code Root declaration) | empty ## Code Root declaration>",
    "missing_key_files": [],
    "worklog_checkout": "<main checkout>",
    "source": "<source>",
    "error": "<reader error>",
    "remedy": "declare the delivering checkout in the work item's `## Code Root` section, or pass `--code-root <path>` (or set IMPLEMENT_CODE_ROOT) to the absolute path of the git working-tree root that holds the item's Key Files, then re-run"
  },
  "code_root": null,
  "code_root_source": "<source>",
  "code_root_flag": "<flag>"
}
```

(`code_root_flag` is present only when `--code-root` was passed.)
`cross_repo_refusal.reason` is one of:

| Reason | Meaning |
|---|---|
| `empty_declaration` | the `## Code Root` section is empty |
| `multiple_paths` | the section names several paths |
| `relative_path` | the declared path is not absolute |
| `path_not_found` | the declared path does not exist |
| `not_a_git_root` | the path is not a git working-tree root |
| `key_files_absent_from_worklog_checkout` | no declaration and the Key Files are absent from the worklog checkout |
| `unresolved_code_root` | fallback when the reader supplies no specific reason |

**No-side-effect guarantee.** The refusal happens before any worktree, branch
or child session is created: `phase_start` refuses at Step 6.02 and the claim is
released back to `open` with the assignee cleared; `phase_parent` and
`phase_drive` resolve each child before `_invoke_implement start`, lock
acquisition or `spawn_session`, report the same `cross_repo_refusal` verdict and
spawn zero sessions. No worktree, branch, lingering claim or session is left
behind. Recovery is the exact remedy in the message: add the `## Code Root`
declaration, pass `--code-root <path>`, or set `IMPLEMENT_CODE_ROOT`, then
re-run. The isolation-page walkthrough (declaration form, placement, worked
`WL-`/SorraAgents example and bootstrap note) is in
[docs/dev/worktree-isolation.md](worktree-isolation.md#cross-repo-items-the-code-root-declaration).

Regression coverage: `skill/implement/tests/test_cross_repo_worktree.py`
(behaviour) and `skill/implement/tests/test_cross_repo_docs.py` (these docs
against the shipped constants and report shape).

### Relocated: Implement state file — `repo_root` is always the main checkout

## Implement state file: `repo_root` is always the main checkout

`<worktree>/.implement_state.json` carries `repo_root`, and it always means the
**delivering repository's main checkout root** — never the worktree, never a
path inside it. For an in-repo item the delivering repository is the worklog
checkout; for a cross-repo item it is the resolved code root declared by
`## Code Root`, never the worklog checkout. Every consumer acts on that
delivering checkout: the `dev` fast-forward in `finish`, the parent-branch
sync, the signal handler's `_restore_repo_state`, and
`_remove_worktree(..., repo_root=…)`, whose safety gate refuses a path that
resolves to `repo_root`. A worktree recorded as `repo_root` therefore makes
`finish` raise `REFUSE to remove the repository root` *after* a successful push
and leaves the item `open` (MS-0MVM7NJF70037YU4).

- `phase_start` resolves the value with `_get_repo_root()`, which returns the
  main checkout even when `start` is invoked (or resumed) from **inside** a
  linked worktree. Do not derive it from `Path.cwd()`.
- `finish` and `abort` do not blindly trust an existing value: a `repo_root`
  that is the worktree or inside it is stale. It is rejected (WARNING logs the
  rejected and derived values) and `_resolve_main_repo_root` re-derives the
  main checkout, so already-stranded worktrees finish without hand-edited JSON.
- `_remove_worktree`'s gates stay untouched — the fix supplies the correct root
  rather than relaxing the check.

Full rationale and the resume-from-worktree case:
[docs/dev/worktree-isolation.md](../../docs/dev/worktree-isolation.md#the-state-file-repo_root-is-the-main-checkout).

### Relocated: Dirty main-checkout recovery playbook

## Dirty main-checkout recovery playbook

When `implement.py start` detects a dirty main checkout or orphaned stashes,
follow this decision tree to resolve the issue **without touching the operator's**
uncommitted changes without explicit permission.

### Decision tree: dirty working tree

```
Dirty main checkout detected?
│
├─ Only .worklog/ changes?
│  └─ YES → Safe to proceed. Carry forward.
│
└─ Other uncommitted changes?
   │
   ├─ Are they your own WIP from this session?
   │  ├─ YES → Commit them to a temporary branch or stash (with permission),
   │  │          then create a worktree. Never stash without asking.
   │  └─ NO (someone else's) → STOP. Ask the operator.
   │
   └─ Do you know whose changes these are?
      ├─ YES → Coordinate with the author: commit, revert, or reset.
      └─ NO (stale/unidentified) → Report to operator; DO NOT delete or
                                        stash without explicit permission.
```

### Decision tree: orphaned stashes

```
Orphaned stash detected (no matching open work item)?
│
├─ Stash message contains a work-item ID (SA-XXXXXXX)?
│  ├─ YES → Check if that work item is in_review/completed:
│  │         └─ YES (stale) → Delete: git stash drop stash@{N}
│  │         └─ NO (in-progress elsewhere) → Leave it (another agent owns it)
│  │
│  └─ NO → Stash has no work-item reference:
│         ├─ Can you reconstruct what's in it? (check reflog)
│         │  ├─ YES → Restore: git stash apply stash@{N}, then create a
│         │  │           work item and commit via a worktree.
│         │  └─ NO → Flag for operator review; delete only with permission.
│         └─ Is it clearly a forgotten experiment or test?
│            └─ YES → Safe to delete after documenting in comments.
│
└─ Multiple orphaned stashes?
   └─ Run: scripts/hygiene_check.sh --json for a structured report.
```

### Recovery examples

**Restore an orphaned stash:**
```bash
git stash apply stash@{0}
git stash drop stash@{0}
```

**Delete a confirmed-stale stash:**
```bash
git stash drop stash@{0}
```

**Periodic hygiene check:**
```bash
scripts/hygiene_check.sh
cron: 0 */4 * * * cd /path/to/repo && scripts/hygiene_check.sh >> /var/log/hygiene.log 2>&1
```

### Key rules (always apply)

1. **Never stash, commit, or revert** another user's changes without explicit
   permission — this is the foundational invariant that caused the original
   incident (SA-0MSALRZ3B006FPI5).
2. **Never delete stashes** that reference an open work item — they may be
   needed by another agent.
3. **Always document** stash dispositions in work-item comments for audit trail.
4. **Run `scripts/hygiene_check.sh`** periodically to catch issues early.
### Relocated: Test Anti-Patterns

## Test Anti-Patterns

Review the shared [Test Writing Guidelines](../../skill/shared/test-writing-guidelines.md)
before writing tests (six anti-patterns from a full audit of the
Tableau-Card-Engine suite; 32 low-value files removed). Never write tests
that: (1) grep source instead of asserting behaviour, (2) contain
`expect(true).toBe(true)` or zero assertions, (3) re-implement production
logic, (4) duplicate an existing core test, (5) assert type-level
satisfaction the compiler checks, (6) boot a browser/scene without asserting
anything. Every test must assert observable behaviour via the public API.

### Relocated: Best Practices

## Best Practices

- Follow the steps in order; do not skip steps.
- **Testing is required — TDD preferred, not mandatory.** Write tests first
  whenever practical; test-after is permitted when TDD would complicate
  implementation. When external constraints prevent complete tests, create
  harnesses/mocks and document the limitation. **Do NOT write placeholder
  tests** — track unimplemented features in a work item instead
  ([Test Writing Guidelines](../../skill/shared/test-writing-guidelines.md)).
- No search tools (grep/ripgrep/code search) — rely on work-item context and
  linked docs; if insufficient, run intake interview.
- Keep implementation focused on meeting ACs with minimal changes; never edit
  code outside `src/`/`tests/`/`docs/` unless essential config; never edit
  bundled libraries (`dist/`, `node_modules/`).
- CLI/API work always provides JSON formatted output.
- Document process/decisions/next steps in work item comments; handle errors
  gracefully with actionable remediation.
- Not well-defined → intake interview; implement blockers/dependencies first.
- Follow AGENTS.md policies for branch naming, commit discipline, worktree workflow, and push-to-dev ([AGENTS_GLOBAL](../../AGENTS_GLOBAL.md#implement-the-work-item)); after `in_review`, use the cleanup skill to tidy local feature branches (not `dev`/`main`).
- Use `StatusLifecycle` for all status transitions — never ad-hoc `wl update --status` commands.

### Relocated: Handling Assets

## Handling Assets

- **Graphics/audio:** create in `assets/images/` or `assets/audio/` with a `placeholder_` prefix; reference in comments and commit; optimize size/performance; only use assets you have rights to distribute (attribute where required).
- **Documentation:** update relevant markdown in `docs/`; keep changes clear and accurate.
- **Exception:** `CHANGELOG.md` excluded — managed by the ship skill's release pipeline.

### Relocated: Step 4 — Understand the work item

The item is already claimed from Step 1. **Acceptance criteria are read from
the worklog `acceptance_criteria` table**, not parsed out of the description
prose:

```bash
wl ac show <work-item-id> --json
```

Each criterion arrives as an addressable row — `id`, `text`, `position`,
`status` (`met`/`unmet`/`partial`/`modified`), plus `originalText` and
`modificationJustification` for a `modified` row — so cite criteria by their
stable `id` and restate their per-criterion status. On a migrated store the
table, not the `## Acceptance Criteria` section, is the source of truth for
criteria.

**Fallback for un-migrated stores.** A store that has not run
`wl doctor upgrade` has no `ac` command, and an item may have no rows even
after migration. When `wl ac show` fails (unknown subcommand, non-zero exit,
non-JSON output, `{"success": false}`) or returns an empty table, fall back to
`wl show <work-item-id> --json` and read the `## Acceptance Criteria` prose
section. The shared reader
`skill/shared/tree_coverage.py::fetch_acceptance_criteria` implements exactly
this order, marking table rows `source="table"` and fallback rows
`source="prose"`, so no skill re-implements the fallback.

**AC status is advisory in this phase** (ContextHub decision Q3). The back-fill
leaves 15,172 criteria `unmet`, so **no skill gates closure on AC status**: it
is a progress hint, and the completion test remains the criteria themselves. A
`modified` row carries its pre-change wording in `originalText` and the reason
in `modificationJustification`.

`wl show <work-item-id> --json` is still fetched for `description`, `status`,
`stage` and `comments` — the AC table carries criteria only. Restate
ACs/status; surface blockers/dependencies/missing requirements; inspect linked
PRDs/plans/docs; confirm expected tests/validation.

**Checking for rejected producer audits:** If the work item has been returned
from a producer audit (status not `in_review`/`completed`, or the agent
suspects a prior audit rejected it), fetch the audit record and any related
comments to understand **why** it was rejected:

```bash
wl audit-show <work-item-id> --json
wl comment list <work-item-id> --json
```

- The audit record's `rawOutput` field (under `audit.rawOutput`) contains
  the full audit report including the `Ready to close:` verdict and per-AC
  verdicts with evidence for any `unmet`/`partial` criteria.
- Comments may contain additional context from the producer or previous
  agent sessions.
- **Always use the most recent rejection reason.** If multiple audit records
  or comments reference rejections, compare timestamps (`audit.auditedAt` and
  `comment.createdAt`) and act on the latest. Earlier rejections may have
  already been addressed by subsequent fixes — do not act on stale rejection
  reasons.

4.1. Definition gate (must pass before implementation)

- Verify: clear scope (in/out-of-scope); concrete, testable ACs; constraints and
  compatibility expectations; unknowns captured as explicit questions.
- **Risk/effort gate:** for `plan_complete` items missing `risk` or `effort`, the
  skill automatically runs the effort-and-risk evaluation and persists estimates
  via `wl update` — it does NOT fail the gate (SA-0MTTSWHQE0072N9J).  Items with
  both fields set proceed normally.  If evaluation fails, a warning is logged but
  the run proceeds.

If the gate fails (definition issues only, not missing estimates): (1)
`StatusLifecycle.update_status(<work-item-id>, "open")`; (2) not well-defined →
intake interview (`../intake/SKILL.md`); too large → plan interview
(`/skill:plan`); (3) inform the user and ask whether to restart.

**Producer review:** When the agent cannot proceed because the work item is
ill-defined (unclear scope, untestable ACs, missing constraints) and needs
producer input to resolve, mark the work item as needing producer review:

```bash
wl reviewed <work-item-id> true
```

This flags the item so the producer knows the work item needs clarification
before implementation can proceed. The agent should STOP and wait for the
producer's response.

**Missing risk/effort estimates.** When a `plan_complete` item is missing
`risk` and/or `effort` fields, the implement skill runs the
[effort-and-risk skill](../../skill/effort-and-risk/SKILL.md) automatically to produce
and persist estimates via `wl update --risk/--effort`.  Items with both fields
already set proceed normally — no gate error, no behaviour change for items
that are already sized.  The evaluation runs before the worktree is created
(Step 6.1) so the dispatcher can re-classify the item as implement-dispatchable
after estimates are persisted.  If the evaluation fails (orchestrator not
found, subprocess error, timeout), the skill logs a warning and proceeds
without estimates — it does **not** block the run (SA-0MTTSWHQE0072N9J).

4.2. Detect "already implemented" and close gaps (if applicable)

Before creating a worktree, check whether the work item has **already been
implemented** but is stuck in a wrong state/stage. Detection signals include:

- The implement skill has previously reported the work as completed with a
  commit hash (the skill's own output — not inferred from status alone).
- The item's status/stage is inconsistent (e.g. `in_progress` with a commit
  already on `dev`, or `completed` without `in_review`).
- A recent audit report indicates prior completion but unmet ACs or gaps.

If **any** detection signal applies:

1. Run the audit to get a current picture:
   `/skill:audit <work-item-id>` (reuse a recent audit if one exists from
   the same session; the most recent audit report may predate later fixes).
2. Review the audit report (`audit_report_<id>.md`) for gaps: unmet ACs,
   failing tests, missed requirements.
3. **If gaps exist:** fix them inline as part of the current item's
   implementation — write tests, code, or docs as needed. Do **NOT** create
   new work items for gaps (they are closed inline per the intake decision).
   Large gaps that exceed the scope of minimal remediation → record as a
   `discovered-from:<work-item-id>` work item instead.
4. **If the audit is clean** (no gaps): report the summary and skip further
   implementation — the item is done, just needs a status/stage update.
   Proceed directly to Step 9 (Commit, Push to dev and mark in_review).

If **no** detection signal applies (the item genuinely needs implementation):
proceed to Step 4.3.

4.3. Detect duplicate work items (if applicable)

Before creating a worktree, check whether an **overlapping completed work item**
exists that may already cover this item's scope. This is distinct from
Step 4.2 (which detects work *already implemented in the repository* by a prior
session). Step 4.3 detects work items that describe overlapping or duplicate
scope.

1. **Search:** `wl search <keywords> --json` using 3–6 keywords from the work
   item's title and description. Also try `wl list --status completed --json`
   for completed items with matching tags.
2. **Review:** For each candidate, read its description and acceptance criteria.
3. **Compare ACs:** Are all acceptance criteria of this item fully satisfied by
   the existing item?
   - **Yes (full duplicate):** Close the current item. Comment: `"Duplicate of
     <existing-item-id>: all acceptance criteria are met by that item. Closing
     to avoid redundant work."` Then:
     `wl close <id> --reason "Duplicate of <existing-item-id>: work already
     completed" --json`
   - **No (partial overlap):** Rewrite the description and ACs to address only
     the differences/gaps. Comment: `"Rewritten to address differences from
     <existing-item-id>: <summary of differences>."` Link as related work.
   - **No (no overlap found):** Proceed normally. Note:
     `"Duplicate check performed — no overlapping completed item found."`
4. **Idempotence:** Re-running produces the same result; do not re-close or
   re-rewrite an already-closed item.

After this step (or after closing/rewriting), proceed to Step 5.

### Relocated: Final cleanup (belt-and-suspenders)

Final cleanup (belt-and-suspenders)
---------------------------------------

Before exiting at any point, `wl show <work-item-id> --json`; if `status: in_progress` and work is incomplete (not at Step 9), reset via `StatusLifecycle.update_status(work_item_id, "open")` to prevent orphaned `in_progress` items blocking other agents.

### Relocated: Status Transition Matrix

## Status Transition Matrix

| Phase | Mechanism | Status | Stage |
|-------|-----------|--------|-------|
| Claim (Step 1) | `update_status(id, "in_progress", assignee="<AGENT>")` / `phase_start()` (status-only; stage unchanged) | in_progress | unchanged |
| Epic/parent all children done (5.1) | `update_status(id, "completed", stage="in_review", assignee="")` | completed | in_review |
| Final (Step 9) | `with StatusLifecycle(id, assignee="<AGENT>", target_stage="in_review"):` / `phase_finish()` (release is the helper's default). The terminal write is the run's **last lifecycle action**: the read-only post-push verification, the completion comment and the (non-deferred) worktree removal precede it (SA-0MVXUSK02003ZMDN) | completed | in_review |
| Abort (dirty/gate/user/error/termination) | `update_status(id, "open", assignee="")` via `phase_abort()` (error: context manager restores original; termination: final cleanup resets) | open | unchanged |
| Interrupted after the commit/push (signal or failure before the terminal write) | `_safety_reset_if_in_progress()` / the failure handler's `update_status(id, "open", assignee="")`, plus one deduplicated `Run interrupted:` record naming the commit and resume command (SA-0MVXUSJJY009HMQ0) | open | unchanged |

> **All abort/failure transitions reset to `open` and clear the assignee.** Never leave a work item in `in_progress` unless actively implementing; never leave a completed or released item on an assignee hold.

### Relocated: Scripts (canonical runner & modules)

## Scripts (canonical runner & modules)

This skill does not ship a single orchestrator script — implementation follows
the steps above and invokes project-local build/test and linters. When a
repository provides an "implement" helper script, prefer it for deterministic
behavior.

Build/test steps for repos without build/test tooling:
[docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md).

Example commands (documentation example, SA-0MPYMFZXO0004ZU4):

```bash
wl show SA-0MPYMFZXO0004ZU4 --json
git push origin HEAD:refs/heads/dev   # ship.js pushToDev preferred
python3 -c "from skill.shared.status_lifecycle import StatusLifecycle; StatusLifecycle.update_status('SA-0MPYMFZXO0004ZU4', 'completed', stage='in_review')"
```

### Relocated: Final step — standardized end-of-session report

## Final step: standardized end-of-session report

Render the canonical end-of-session report (helper: [`../report/SKILL.md`](../../skill/report/SKILL.md)) as the **last step**, replacing any ad-hoc end-of-session summary:

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> \
  --skill-name <skill_name> \
  --headline "<1-3 sentence headline summary>" \
  --ac "<AC# description>|<verification metric>|met" \
  --ac "<...>|<...>|unmet" \
  [--producer-actions "<producer actions needed to complete the CURRENT stage; blocking only — omit for 'None needed'>"] \
  [--notes "<freeform context/caveats/assumptions>"] \
  [--next-action <review|plan|implement|...>]
```

For plain leaf sessions the report render is followed by the
[final cleanup step](#final-cleanup-step-remove-the-retained-worktree-plain-leaf-sessions) — the session's **last** bash command (see Step 9).

The script prints the rendered report to stdout — **paste it verbatim into
your final response**, so the operator sees the report itself (not just the
tool call), then close with: `<work-item-id>: <one-line summary>`, followed by
`</end_session>` on its own line as the very last line — nothing after it. Do
NOT re-summarize the report in a different format — the report is the summary.
When the session ends in a terminal state with no open questions for the
operator, emit the marker; if the session ends with questions for the operator,
do not emit the marker.

### Relocated: Final cleanup step — remove the retained worktree (plain leaf sessions)

## Final cleanup step: remove the retained worktree (plain leaf sessions)

A plain leaf session that ran `implement.py finish <work-item-id> --keep-worktree`
(or exported `IMPLEMENT_KEEP_WORKTREE=1`) owns the removal of its own
worktree — no one else will do it. Run it after the end-of-session report
above, as the session's **very last** bash command:

```bash
python3 $(skill_path implement)/scripts/implement.py cleanup <work-item-id> --json
```

This must be the session's **last** bash command: `cleanup` deletes the tree
this session stands in (its cwd), so every later bash call would fail with
`Working directory does not exist` — which is why the report comes **first**.
After `cleanup` returns you may still render the final response text (that is
not a bash command), but you cannot run another command. The post-push
verification is not repeated here: it already ran inside `finish`, before the
terminal write (SA-0MVXUSK02003ZMDN).

**When `cleanup` reports `retained_dirty` or `retained_non_terminal`:** the
tree was kept on purpose — never force it (the action has no force switch).
Record the retention in a work-item comment (state the `reason` and `remedy`
from the report) and stop; a dirty or non-terminal tree is retained as a
reported outcome, and re-running `cleanup` later is safe after the tree is
clean and the item is terminal (`already_absent` is a reported no-op
success).

- **Driven child sessions** (`IMPLEMENT_DRIVE_ACTIVE=1`) — do **not** run
  `cleanup` here: `implement.py drive` removes the worktree after this
  session has exited (terminal child, clean tree only, SA-0MVTE8XAJ002IUDR).
- **Parent/parent-phase flows** — do **not** run `cleanup` here:
  `phase_parent` finishes each child in its own subprocess and removes that
  child's worktree there.

See [Worktree removal
ownership](#worktree-removal-ownership-sa-0mvte8xaj002iudr) in Step 9 and
[docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md#the-session-side-removal-action-implementpy-cleanup-id)
for the full contract.

## Agent round trips and skill-read overhead (SA-0MXP8K3O80070YAN)

The implement leaf brief (`skill/implement/SKILL.md`) carries the concrete
batching rule and a reference map so a leaf run does not open the whole
reference:

- **Batching rule.** One `bash` call for independent probes; no per-file
  `read` when one command (`rg -n`, `rg --files`, `wc -l`, `sed -n`) answers
  the question; one `wl --json` call per question; capped probe output.
- **Reference map.** `docs/dev/implement-skill-reference.md` is a lookup:
  grep the named heading and read only that section's line range, only when
  its trigger fires (finish refusal, push race, confinement refusal, submodule
  re-sync, no-op finish, auto-blocker refusal, drive recovery, dirty main
  checkout, worktree removal, `start` base ref).

### Tracked measure: `scripts/measure_agent_round_trips.py`

The tracked metric is the per-session median of the agent's round trips and
non-bash time, computed identically before and after:

| Metric | Definition |
|---|---|
| implement session | first record in `[since, until)` under a matching project path whose bash calls invoke the implement skill (`implement.py start\|finish\|drive\|parent\|cleanup\|clean` or `skill:implement`) — the same selection as `measure_finish_contention.py` |
| `read_search_calls` | paired `bash` calls whose first executable (after an optional `cd … &&` prefix) is a file read/search utility (`rg`, `grep`, `find`, `cat`, `sed`, `head`, `tail`, `ls`, `wc`, `stat`, `file`, `tree`, `du`, `jq`, `awk`, `less`, `nl`, `cut`, `sort`, `uniq`, `diff`, `readlink`, `realpath`), excluding `implement.py`/`run_tests.py` commands |
| `non_bash_minutes` | `(session span − summed paired bash call duration) / 60`: the LLM turns' wall-clock time |
| `evaluable` | `sessions >= --min-sessions` (default 20) — the cohort size the tracked measure requires |

```bash
# Re-derive the recorded baseline (2026-11-25 to 2026-12-15).
python3 scripts/measure_agent_round_trips.py --project SorraAgents \
    --since 2026-11-25T00:00:00Z --until 2026-12-16T00:00:00Z --json

# After >=20 implement sessions have run on the landed guidance:
python3 scripts/measure_agent_round_trips.py --project SorraAgents \
    --since <landing ISO timestamp> --baseline before.json --json
```

**Recorded baseline window (2026-11-25T00:00Z to 2026-12-16T00:00Z, 222
implement sessions):** median read/search rounds **19** per session (5,301
total), median bash calls **59**, median non-bash minutes **13.1** (matching
the 13 min non-bash baseline in the epic evidence), median session span
**61.5 min**. The evidence's 31 read/search calls/session came from a narrower
worktree-only selection; the tool's selection and definition are the
comparable before/after pair. The **after** window is measured on the first
`>=20` implement sessions that start after the guidance lands and recorded on
the work item.

### Finish retry rate (1.7×) — cause recorded

Measured over the same window (222 implement sessions, 155 of which launched
`finish`): **261 `finish` launches** = 155 first launches + **106 relaunches**
(1.68 launches per finishing session — the recorded ~1.7×). Broadcast
classification of the relaunches:

| Cause preceding a relaunch | Relaunches | Share |
|---|---|---|
| previous launch was backgrounded (outcome arrived via `wait_for_job.py`; agent relaunched) | 50 | 47% |
| foreground Bash-tool timeout (`Command timed out after 300–1800 s`, shorter than the 1,449 s median gate) | 32 | 30% |
| documented refusal (`test_failure` 4, `no_commit_no_signal` 2, `full_suite_red` 2, `no_client` 2, `no_refactor_flag` 1, `placement_violation` 1, unknown 3) | 13 | 12% |
| interrupted mid-run (SIGTERM/SIGINT) | 7 | 7% |
| rerun after a completed run | 3 | 3% |

So ~77% of relaunches are orchestration timeouts/relaunches, not genuine
fix-and-retry loops: the full-suite gate (median 24 min) outlives a foreground
Bash-tool call, and a backgrounded launch leaves the agent to relaunch.
`SKILL.md` Step 9 now states the fix — launch `finish` once in the background,
wait once with `wait_for_job.py`, and `pgrep` before any relaunch; never start
a second `finish` while the first is alive. The 13 refusal-driven relaunches
are legitimate: each names a documented gate reason and is fixed before retry.

## Appendix — pre-condensation implement brief (SA-0MWY541XK002SV8V)

This appendix archives the `skill/implement/SKILL.md` body **verbatim** as it
stood immediately before the 2026-12 size reduction (23,719 B -> 13,223 B, a
44.2 percent cut). The condensed brief still carries every operational rule,
gate and required wording; this archive preserves the longer phrasing of each
rule so no functional instruction is lost - a maintainer can compare the two
texts section by section. Workflow semantics are unchanged. Relative links
here are interpreted relative to `docs/dev/`.

````markdown
---
name: implement
description: "Write tests, docs, and code for a Worklog item via a deterministic workflow. Use when: 'Implement <id>'."
---

## Purpose

Deterministic workflow for completing a Worklog work item through code,
tests and docs.

## Inputs

- work-item id: required; validate `<prefix>-<hash>`, prompt if missing.
- Optional freeform guidance may shape the approach.

## Outputs

- Tests and implementation code meeting ACs, committed and pushed to `dev`.
- Work item updated to `in_review` (NOT closed; stays open until release).

## References to Bundled Resources

- Deep reference (relocated detail, tables, guard matrices):
  [docs/dev/implement-skill-reference.md](../../docs/dev/implement-skill-reference.md).
- Intake/interview helpers: `intake`, `plan`, `interview`.
- [Test writing guidelines](../shared/test-writing-guidelines.md),
  [background jobs](../shared/background-job-etiquette.md),
  [status lifecycle](../shared/status_lifecycle.py),
  [handling assets](../../docs/dev/implement-skill-reference.md#relocated-handling-assets),
  [timeouts](../../docs/dev/implement-skill-reference.md#relocated-test-timeout-configuration).
- [Tool output budget](../shared/tool-output-budget.md) — size before you read.

Security note — **protected branches** (`main`/`master`/`HEAD`) and **creating
PRs** require explicit operator permission: never push to them or open PRs
automatically. Pushing the feature branch into `dev` (Step 9) is
**pre-authorized by this workflow** — the pre-push hook blocks
`main`/`master`/`HEAD` only — and needs no further approval when the build
passes and the test gate is green. `implement.py finish` validates with the
**full suite on a gated dev/main push** (once — the pre-lock verdict reuses
the gate's tree-bound result) or **changed scope otherwise**; the **dev-push
integration gate** (`run_tests.py --scope full` in the pre-push hook) serves
that verdict and the ship release gate re-runs it on the merged dev→main tree.

Privacy note: avoid secrets/tokens/PII in comments or PR bodies; mask/redact
sensitive values.

## StatusLifecycle Integration

All status transitions go through the shared `StatusLifecycle` context manager
([../shared/status_lifecycle.py](../shared/status_lifecycle.py)); never ad-hoc
`wl update --status` (StatusLifecycle is the only path). `implement.py`
uses it automatically (`phase_start` claims `in_progress`, `phase_finish` lands
`completed`/`in_review`, `phase_abort` resets to `open`); manual:
`StatusLifecycle.update_status(id, status, stage=…)`.

- **Actively worked ⇒ `in_progress`** — `require_claimed` / `ensure_claimed`.
- **Assignee release on every terminal outcome** — `finish` clears it; every
  abort reset to `open` passes `assignee=""`
  ([invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)).
- **Terminal status on both finish paths** — persisted, read back, loud on loss
  (`tests/test_finish_no_diff_status.py`).

Deep detail:
[reference — StatusLifecycle](../../docs/dev/implement-skill-reference.md#relocated-statuslifecycle-integration).

## No-op finish: refusal by default, `--verification-only` opt-in

`finish` refuses a worktree with no commit **attributable to the item**
(`success: false`, `steps.commit.reason = "no_commit_no_signal"`): no push,
terminal write or completion comment, and the item is released to `open`.

- **Interrupted-push re-run:** a clean worktree whose committing push was
  interrupted is finalised by attributing that prior-run commit; a genuinely
  work-less tree is still refused.
- **Produce work (default):** a commit-less worktree is unfinished — re-enter
  it and produce the work the ACs require, then re-run `finish`.
- **Verification-only (opt-in):** `start <id> --verification-only` records the
  signal in `.implement_state.json`; `finish <id> --verification-only` supplies
  it, pushing a no-op and reporting "no changes".

`drive`/`phase_parent` mark a `no-work` (or opt-in `verification-only`) child
`not-finalisable` — no `finish`, parent not advanced. Deep detail:
[reference — no-commit finalisation](../../docs/dev/implement-skill-reference.md#no-commit-finalisation-refusal-by-default---verification-only-opt-in).

## Import layout of `implement.py` (SA-0MY5PLPZM002RV0L)

`skill/implement/scripts/implement.py` imports in two strata, and the split is
load-bearing, not stylistic:

- **Top-level stdlib block** — every stdlib import sits above the first
  non-import module statement, so `ruff check --isolated --select E402` and the
  non-isolated `ruff check` (which reads `ruff.toml`) both report zero E402
  findings for the file. `import fcntl` stays wrapped in its `try/except` for
  non-POSIX platforms; the `from` imports that used to follow it
  (`collections.abc`, `dataclasses`, `datetime`, `pathlib`, `typing`) live in
  this block.
- **Bootstrap-gated first-party imports** — the `_SKILLS_ROOT` insertion onto
  `sys.path` must run *before* `import_guard`, `build_cache`, `test_cache` and
  `test_runner`, so those four imports carry a targeted `# noqa: E402` with an
  explanatory comment rather than being reordered.

The ruff exemption itself stays **test-module scoped** (`ruff.toml`
`[lint.per-file-ignores]` — producer decision SA-0MY4F94HH008NMZI Option A):
silencing production-code E402 by adding `implement.py` to `per-file-ignores`
would hide the next real one, and would break the guards in
`skill/implement/tests/test_implement_import_layout.py` and
`tests/test_residual_lint_findings.py`, which pin both the zero-finding
verdict and the bootstrap ordering.

## Project-local extensions

`.pi/skills_extensions/implement/` may carry `SKILL_PREFIX.md` (surfaced by
`start`), `SKILL_POSTFIX.md` (surfaced by `finish`) and `extension.json` with
`ignoreDirtyPaths` (expected-dirty prefixes that do not fail the dirty-tree
gate). Absence is a no-op; a malformed extension releases the item to `open`.
See [docs/dev/skill-extensions.md](../../docs/dev/skill-extensions.md).

## Best Practices

- Follow the steps in order; do not skip steps.
- **Testing is required — TDD preferred, not mandatory.** Write tests first
  whenever practical; test-after is permitted when TDD would complicate
  implementation. External constraints prevent complete tests → create
  harnesses/mocks and document the limitation. **Do NOT write placeholder
  tests** — track unimplemented features in a work item instead.
- No search tools (grep/ripgrep/code search) — rely on work-item context and
  linked docs; if insufficient, run intake interview. Keep changes focused on
  ACs; never edit `dist/`/`node_modules/`; CLI/API work always provides JSON.
  Document decisions in work-item comments; handle errors with actionable
  remediation.
- Follow AGENTS.md policies for branch naming, commit discipline, worktree
  workflow, and push-to-dev
  ([AGENTS_GLOBAL](../../AGENTS_GLOBAL.md#implement-the-work-item)); after
  `in_review`, use the cleanup skill to tidy local feature branches (not
  `dev`/`main`). Use `StatusLifecycle` for all status transitions.

## Background Job Etiquette

Follow the shared
[background-job etiquette](../shared/background-job-etiquette.md): launch with
a tailable log, then **one** completion-driven wait
(`../shared/wait_for_job.py`); never poll with `sleep N`.

## Gate failure diagnosis

A red finish gate reports a machine-readable `reason`; read it first:
[reference — reading a gate failure](../../docs/dev/implement-skill-reference.md#relocated-reading-a-gate-failure--reason-and-its-facts-sa-0mvtet8kq0031r6z).

## Status Safety & Abort Handling

**Every abort/failure path MUST reset status to `open`** (with `assignee=""`)
to release the lock — an orphaned `in_progress` item blocks work. Full
scenarios and reset semantics:
[reference — status safety](../../docs/dev/implement-skill-reference.md#relocated-status-safety--abort-handling).

## Steps

Execute the following steps in order. Do not skip steps. Record outputs in
work-item comments as you proceed.

1. Set status and safety gate

Claim with a **status-only** update:
`StatusLifecycle.update_status(<work-item-id>, "in_progress", assignee="<AGENT>")`
(or `implement.py start`). Do **not** pass `stage="in_progress"` — it is a
status, not a stage; `wl` applies both atomically and would reject the update.

> **Code Freeze gate:** `implement.py start <id>` checks the Code Freeze
> marker (`.worklog/code-freeze.json`) **before**
> claiming; a release in progress refuses the run without changing the item
> status. No `--force` bypass; fail-open when the marker is missing/corrupt.

2. Safety gate: handle dirty working tree

`implement.py start` performs this gate automatically (a **Key-Files-aware**
gate). Run `git rev-parse --is-inside-work-tree` and
`git status --porcelain=v1 -b`.

**CRITICAL: Never stash, commit, or revert the user's uncommitted changes
without explicit permission** — they may be user-authored work; stashing them
without asking can strand that work and is forbidden. When uncommitted changes
exist, STOP and ask the operator how to proceed (commit, stash, revert, or
abort); act only after the operator explicitly chooses.

- Dirty paths that do **not** overlap the description's Key Files section are
  left untouched in the main checkout and a clean worktree is created from
  `HEAD`; a dirty path that overlaps Key Files — or no Key Files section —
  asks the operator. Project-declared expected-dirty paths (`ignoreDirtyPaths`)
  do not stop the gate. The gate protects the **main checkout** only; inside a
  linked worktree it is skipped (those dirty files are the agent's own work).

3. Stash hygiene gate (warn on orphaned stashes)

`implement.py start` inspects `git stash list`; stashes that reference an open
work item are matched, others are reported **orphaned** as a **WARNING**
(fail-open; `--allow-orphaned-stashes` acknowledges). Triage each orphan:
restore-and-commit via a proper work item, or delete if stale — never delete a
stash without explicit permission. `scripts/hygiene_check.sh` runs the same
check periodically. Recovery playbook:
[reference — dirty main-checkout recovery](../../docs/dev/implement-skill-reference.md#relocated-dirty-main-checkout-recovery-playbook).

That run also reports **stale worktree debris** (trees outside
`.worklog/worktrees/`, or owned by a terminal item) with the operator-only
remedy `git worktree remove <path> && git worktree prune`. It is a notice,
never an exit-code change: [rationale + placement-guard
rule](../../docs/dev/worktree-isolation.md#stale-worktree-debris-the-prune-remedy).

4. Understand the work item

Read acceptance criteria from the worklog `acceptance_criteria` table:

```bash
wl ac show <work-item-id> --json
```

Each criterion is an addressable row (`id`, `text`, `position`, `status`, plus
`originalText`/`modificationJustification` for `modified`) — cite criteria by
`id` and per-criterion status, not as a prose checklist. **Fallback:** a store
that has not run `wl doctor upgrade` has no `wl ac`; when it fails or returns
no rows, read the `## Acceptance Criteria` prose from `wl show` instead (see
the reader `shared/tree_coverage.py::fetch_acceptance_criteria`,
`source="table"` vs `source="prose"`). **AC status is advisory** (ContextHub
decision Q3): no skill gates closure on AC status yet — back-filled `unmet`
rows are a progress hint, not the completion test. Still fetch `wl show` for
`description`, `status`, `stage` and `comments`; restate ACs/status; surface
blockers/dependencies; inspect linked PRDs/plans/docs.

- **Rejected audits:** fetch `wl audit-show <work-item-id> --json` and
  `wl comment list <work-item-id> --json`; act on the **most recent** rejection.
- **4.1 Definition gate:** clear scope, concrete/testable ACs, constraints and
  unknowns. Missing `risk`/`effort` is filled automatically — never a gate
  failure. On a definition failure: reset to `open`, run the intake/plan
  interview, ask whether to restart. Ill-defined → `wl reviewed <id> true` and
  STOP.
- **4.2 Already implemented:** if the skill previously reported completion with
  a commit, or status/stage is inconsistent, run `/skill:audit <id>`, fix gaps
  inline, and if clean proceed to Step 9.
- **4.3 Duplicate work items:** search (`wl search <keywords> --json`) for an
  overlapping completed item; a full duplicate is closed with a comment, a
  partial overlap rewrites this description/ACs to the gaps.

5. Create a worktree from dev

> **MANDATORY — worktree requirement:** all implementation work MUST happen in
> a git worktree created from `dev` — never edit, commit, or push from the main
> checkout. `implement.py finish` refuses changes outside the worktree;
> `implement.py start` creates it for you.
>
> **`cwd` is not sufficient.** Assert the worktree root before your first write
> and keep every write/edit path inside it:
>
> ```bash
> test "$(git rev-parse --show-toplevel)" = "$(pwd)" || exit 1
> test "$(git rev-parse --show-toplevel)" = "$IMPLEMENT_WORKTREE_PATH" || exit 1
> ```
>
> Never edit through an absolute path under the main checkout — `phase_parent`/
> `drive` fail closed on a driven child whose work landed there, and a
> **sibling worktree** (another item's linked worktree) is equally forbidden —
> refuse any write whose path resolves into one. Run `wl` worktree-safely with
> `wl --worklog-dir <main-checkout>/.worklog …`. See
> [docs/dev/worktree-isolation.md](../../docs/dev/worktree-isolation.md).
>
> **Driven red-gate rule:** a driven session (`IMPLEMENT_DRIVE_ACTIVE=1`)
> whose first `finish` gate is red for a failure it did not introduce triages
> (creates the work item, records the block) and **stops** — never
> `implement.py start` that item, never edit its (or any) worktree.

```bash
git worktree add --track -b wl-<WIP-id>-<short-slug> .worklog/worktrees/wl-<WIP-id>-<short-slug> dev
cd .worklog/worktrees/wl-<WIP-id>-<short-slug>
```

> **Orphaned branch left by an abort?** `start` reconciles the leftover
> `wl-*` branch: delete if unmodified, reuse if it has commits. Ref:
> [reference](../../docs/dev/implement-skill-reference.md#relocated-step-5--create-a-worktree-from-dev-and-branch-inside-it).
>
> **`node_modules` is a worktree-local link farm:** `start` materialises
> per-package and nested symlinks (supersedes whole-directory symlink). **Do NOT run `npm install` inside a worktree** — it
> corrupts the shared install. Submodules initialise before `node_modules`
> (failures **WARNING**). Ref:
> [reference](../../docs/dev/implement-skill-reference.md#relocated-step-5--create-a-worktree-from-dev-and-branch-inside-it).
>
> **Shared package built at start:** missing/stale `packages/shared/dist`
> builds (no-op without it); failure is one `npm run build:shared` message.
> See ContextHub `docs/dev/wl-shared-dist-diagnostic.md`.

`implement.py start` handles the rest (idempotent resume, stale-resolution
gate).

6. Implement

- Open/in_progress blockers or dependencies → implement them first.
- **Write tests first** (TDD preferred) — at least one test file before
  editing implementation code; minimal, focused changes. External constraints
  prevent complete tests → harnesses/mocks/placeholders, documented.
- **A clean, commit-less worktree is unfinished work.** If the ACs need a
  change and the tree has nothing to commit, the empty diff is not done —
  `finish` refuses the terminal write. Produce the work the ACs require and
  re-run `finish`; reserve `--verification-only` for items whose sole
  deliverable is an operational run recorded as evidence.
- Discovered additional work →
  `wl create "<title>" --deps discovered-from:<work-item-id> --json`.
- Once all ACs are met: **build** (no errors), then validate via `/skill:test`
  ([test skill](../test/SKILL.md)). `run_tests.py` must go through the
  test-skill runner — only it records the per-repo cache the audit reads.
  Update docs (except `CHANGELOG.md`).

6.1. Parent recursion (epic/parent items only)

**Preferred: drive every child in one invocation.**

```bash
python3 $(skill_path implement)/scripts/implement.py drive <parent-id>
```

`phase_drive()` spawns a fresh Pi session per child in that child's own
worktree, waits, then advances the parent — one session and one worktree per
child, serial in dependency order. Pane-driving flags (`--pane-sessions`,
`--no-pane-sessions`, `--focus`/`--no-focus`,
`IMPLEMENT_DRIVE_PANE_SESSIONS=1`, `IMPLEMENT_DRIVE_ACTIVE=1`) are opt-in
(needs `HERDR_ENV=1` + herdr) and
fail-open to the headless `pi -p` spawner (default for the downtime worker,
audit dispatch and CI).

**Blocked children are re-validated.** A `blocked`
child is re-checked against its `wl dep` edges and `Blocked by …` line: a
non-terminal/unresolvable blocker ⇒ `skip-blocked` (with `blocking_ids`) —
for **ineligible blockers only**; an eligible blocker is auto-implemented
instead; all terminal ⇒ the block is stale and the child starts. A future `startOn`
is a `skip-not-before` soft wait (`not_before_children`). Precedence:
`skip-terminal` → `skipped-held` → `skip-in-progress` → `skip-not-before` →
`skip-blocked` → `implement`. Vocabulary (`blocking_ids`, `blocker_details`,
`stale_blocks`, `unvalidated_blocks`, `unresolved_blockers`, extended
`blocked_children` entries) and parsing rule:
[reference](../../docs/dev/implement-skill-reference.md).

**Driven-session lock holder.** The long-lived driver,
not the short-lived `start` subprocess, holds the child's per-child lock for
the session's whole lifetime (`IMPLEMENT_CHILD_LOCK_TOKEN` re-entry, released
on every spawner outcome); a killed driver is the residual window
([reference](../../docs/dev/implement-skill-reference.md#per-child-implementation-lock-sa-0mvq7vmrl00498yb)).
`--infra-retry-limit N` (5; 2 s doubling to a 30 s cap) bounds finish and
spawn retries. **Manual fallback:**
`python3 $(skill_path implement)/scripts/implement.py parent <parent-id>` —
no children = leaf; all-terminal children advance the parent to
`completed`/`in_review`; otherwise `phase_parent` finishes children whose
worktrees hold changes and starts the next one. A blocked invoked item starts
**nothing** (`parent_blocked_by`). Full contract:
[reference — parent recursion and drive](../../docs/dev/implement-skill-reference.md#relocated-step-61--parent-recursion-epicparent-items-only);
failure recovery:
[reference — drive failure recovery](../../docs/dev/implement-skill-reference.md#drive-failure-recovery-bounded-finish-attempts-reconciliation-and-reset).

7. Automated self-review

Build and lint; fix issues. Passes: completeness, dependencies & safety,
scope & regression, tests & acceptance, polish & handoff. Small, goal-aligned
edits; intent changes → stop.

8. Optional refactor step

`python3 $(skill_path refactor)/scripts/refactor.py <work-item-id>` —
session-introduced smells fixed immediately; pre-existing smells create
Worklog items with REFACTOR comments. Skip with `--no-refactor`. See
[../refactor/SKILL.md](../refactor/SKILL.md).

9. Commit, Push to dev and mark in_review

- **Plain leaf flow — run the finish with the deferral flag:**

  ```bash
  python3 $(skill_path implement)/scripts/implement.py finish <work-item-id> --keep-worktree
  ```

  `finish` builds, tests (the full suite once on a gated dev/main push, the
  changed-scope gate otherwise), commits, pushes to `dev`, verifies post-push
  and marks the item `in_review`; the terminal write and assignee release are
  its **last lifecycle action** — nothing
  lifecycle-relevant runs after it. A commit-less finish is refused unless the
  verification-only opt-in is present — see
  [No-op finish](#no-op-finish-refusal-by-default---verification-only-opt-in).
  `--keep-worktree` (or
  `IMPLEMENT_KEEP_WORKTREE=1`) defers worktree removal; driven children never
  pass it (`IMPLEMENT_DRIVE_ACTIVE=1` defers).

  **One bounded wait — never a retry loop.** `finish` waits **inside the
  call** for the main-checkout lock (default 15 minutes,
  `IMPLEMENT_FINISH_LOCK_TIMEOUT`; `0` = fail-fast), reports the holder and
  proceeds when released. Run it **once** — never in a `for attempt …;
  finish; wait_for_job.py` retry loop.

  **A lost push race rebuilds before the retry push.** A non-fast-forward
  recovery rebases the feature branch and then **rebuilds** the rebased
  worktree before the retry push, so the full-suite gate never measures a
  stale gitignored artefact such as `packages/shared/dist`; a built-tree
  freshness guard also rebuilds when `HEAD^{tree}` changed since the last
  build. A rebuild failure **fails closed**: no push,
  an actionable comment, the item reset to `open`. The uncontended path still
  pays exactly one build, and a stale-shared symptom is diagnosed against
  `packages/shared/dist`, never the pushed change set.

- Follow the mandatory **build → test → commit** order.
- **Add the `## Impact` sentence before finishing.** A newly completed item's
  description must carry an `## Impact` section: one sentence describing the user-experience impact — not a technical summary.
- **Do NOT create a Pull Request to `main`.** Push the feature branch into
  `dev` via the ship skill (`pushToDev()` from
  `$(skill_path ship)/scripts/ship.js`, preferred) or
  `git push origin HEAD:refs/heads/dev`. `dev` is not protected; only `main`,
  `master`, `HEAD` are blocked.

  > **Pushing from a worktree:** the pre-push `wl sync` refuses from a
  > worktree. Sync from the main checkout, then push with
  > `WORKLOG_SKIP_PRE_PUSH=1 git push origin HEAD:refs/heads/dev`.

- **Post-push parent sync / worktree base:** `finish` fast-forwards local
  `dev` to the pushed tip; `start` refreshes it, then forks from
  `refs/remotes/origin/<parent>` whenever the local parent is not that
  published tip (behind/ahead/diverged) — never force-updating it — recording
  `steps.worktree_base` (`method, ref, base, reason, skipped_local, ahead,
  behind`) and naming the base + counts on the start/resume comment. A failed
  fetch falls open to the local branch.
- **Worktree removal ownership.** A plain leaf session removes its own tree
  with `implement.py cleanup <work-item-id>` as its **last** bash command; a
  driven child (`IMPLEMENT_DRIVE_ACTIVE=1`) — **do not remove your own
  worktree** — `implement.py drive` removes it after exit; a parent/parent-phase
  flow (`phase_parent`) removes each child's tree in its subprocess. Never
  remove a live cwd. See
  [reference — worktree removal ownership](../../docs/dev/implement-skill-reference.md#worktree-removal-ownership-sa-0mvte8xaj002iudr).

  **Why rebuild?** `dist/` is gitignored; `git pull` does not update it.
- **Close your response with:** `<work-item-id>: <concise-summary>` then
  `Work committed to dev`. Without `finish`, mark `in_review` via
  `StatusLifecycle.update_status(<work-item-id>, "completed", stage="in_review")`
  — never after `finish` returns.

Full finish contract (finish lock, verified sync, refusal recovery, push
timeout, gate reasons, terminal read-back):
[reference — finish and push](../../docs/dev/implement-skill-reference.md#relocated-finish-lock-verified-sync-and-refusal-recovery).

## Status Transition Matrix

Claim → `in_progress`; Step 9 → `completed`/`in_review` (assignee released);
every abort/failure → `open` with `assignee=""`.
[Full matrix → reference](../../docs/dev/implement-skill-reference.md#relocated-status-transition-matrix).

## Scripts (canonical runner & modules)

No single orchestrator; use project-local build/test/linters
([reference](../../docs/dev/implement-skill-reference.md)).

## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name implement --headline "<1-3 sentence summary>" --ac "Worktree created | implement.py start | met" --ac "Build and tests green | build/test output | met" --ac "Commit pushed to dev | git log | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

## Final cleanup step: remove the retained worktree (plain leaf sessions)

A plain leaf session that ran `implement.py finish <work-item-id>
--keep-worktree` (or exported `IMPLEMENT_KEEP_WORKTREE=1`) owns its tree's
removal. Run it after the end-of-session report, as the session's **very last**
bash command:

```bash
python3 $(skill_path implement)/scripts/implement.py cleanup <work-item-id> --json
```

The post-push verification and completion comment already ran inside `finish`,
before the terminal write. A `retained_dirty`/`retained_non_terminal` outcome is
a reported retention — never force it (no force switch). Driven child and
parent/parent-phase sessions do **not** run `cleanup` here. See
[reference — worktree removal ownership](../../docs/dev/implement-skill-reference.md#worktree-removal-ownership-sa-0mvte8xaj002iudr).
````
