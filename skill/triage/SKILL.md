---
name: triage
disable-model-invocation: true
description: "Triage test failures: search or create critical test-failure work items. Use when triaging failing tests."
---

Purpose
-------

Deterministic helper for agents that detect failing tests they do not own. Searches Worklog for matching incomplete `test-failure` issues or creates one using the repository template.

When to use
-----------

When an agent observes a failing test outside its current change set.

Inputs
------

JSON payload (flat or under `failure_signature`):

- `test_name` (required) — failing test name
- `stdout_excerpt`, `stack_trace`, `commit_hash`, `ci_url` — optional context
- `parent_work_item_id` — optional; creates the test-failure item as a child that blocks this work item

Outputs
-------

`{ issueId, created: bool, matchedId?: id, reason: string }`

References
----------

- Template: `./resources/test-failure-template.md`
- Runbook: `./resources/runbook-test-failure.md`
- Test-writing anti-patterns to avoid when creating test-failure work items:
  [Test Writing Guidelines](../shared/test-writing-guidelines.md)
- Tool-output budget to follow when inspecting failures and artefacts:
  [Tool output budget](../shared/tool-output-budget.md)

Script
------

`$(skill_path triage)/scripts/check_or_create.py` — implementation using `wl` CLI.

Matching Heuristics (in order)
------------------------------

1. **Exact test name** in title/body of incomplete `test-failure` issue
2. **Token overlap + stacktrace** — title tokens match AND stacktrace top-frame in issue body
3. **Commit hash or CI URL** present in issue

If multiple candidates, prefer most recently updated.

## Infrastructure suppression: Vitest worker-transport stalls

A birpc worker-transport stall — vitest's fixed 60 s worker RPC budget
(`Timeout calling "onTaskUpdate"`, `onTimeoutError` frames under
`node_modules/vitest`, never a product frame) — is **infrastructure:
suppressed, never filed** — infrastructure to re-run, not a code failure.
`check_or_create.py` detects it before any lookup or creation through the one
detector the gate classifier owns,
`$(skill_path test)/scripts/gate_reason.py::worker_transport_stall` (never
re-spelled), and returns `notice_code: worker_transport_stall`. The audit
run's triage caller (`$(skill_path audit)/scripts/audit_runner.py`) routes the same
detector beside its `classify_infrastructure_failure` check, so an aborted
full-suite run prints a `notice: [worker_transport_stall]` and its failures
never reach `failures_to_triage`. This suppression is the reason the queue
stops accumulating `[test-failure] node:internal/timers:…` items. Canonical
recurring Phonon render-suite cases: PH-0MXH4FA3U008MYH6,
PH-0MYBW0N65002RC8W, PH-0MXVZX3ES0088RIK.

## Behavior

- **Duplicate closure:** triage avoids duplicates at creation (a matched
  signature appends evidence instead of filing a twin); when a duplicate does
  need closing, it goes through the ContextHub canonical duplicate-closure
  primitive (`WL-0MY632WG50089I1A`), **pending** until it lands — the
  documented fallback is `wl close <id> --reason "Duplicate of
  <existing-item-id>: work already completed" --json`; see the [canonical
  duplicate-closure guidance](../../docs/dev/intake-skill-reference.md#canonical-duplicate-closure).
- **Ownership resolution before creating:** a work item is created in the
  repository [whose code its acceptance criteria will change](../../docs/dev/work-item-ownership.md),
  never blindly in the cwd store. `check_or_create.py` resolves the owning
  store through the shared
  [`resolve_creation_target`](../shared/work_item_ownership.py) helper
  (`parent_work_item_id` — a child created under `--parent` inherits the parent
  item's repository — then the owning path, then the prefix-to-sibling scan;
  unresolved ownership falls back to the current repository's store with a
  warning) and passes `--worklog-dir`. Record `discovered-from:<origin-id>` on
  an item discovered in another repository's work. Procedure:
  [work-item-ownership.md](../../docs/dev/work-item-ownership.md).
- **Infrastructure suppression:** a Vitest worker-transport stall is
  infrastructure — suppressed, never filed (see the section above); the sole
  detector is `$(skill_path test)/scripts/gate_reason.py::worker_transport_stall`
- Conservative matching: return the existing issue id if any heuristic matches
- No match: create a new `critical` issue from the template with assignee `Build`
- Route test execution through the test skill (`/skill:test`) — the Test execution policy in AGENTS_GLOBAL.md prohibits direct test-command invocation by agents
- Enhance existing issues by adding a comment with new evidence (do not overwrite fields)
- **Advance-last rule.** On the matched-issue path the evidence comment and the
  dependency edge are recorded **before** the stage advance to `intake_complete`,
  so the advance is the flow's **last** `wl` mutation — an item never leaves
  `idea` without the evidence that motivated the advance
  (SA-0MXN2QBHJ0095ODO, SA-0MXN5YIFL000KFNW). The create-new-issue path is
  unaffected.

Telemetry: emits `triage.issue.created` / `triage.issue.enhanced` to stderr.

## Examples

```bash
cat <<'JSON' > payload.json
{
  "test_name": "tests/test_example.py::test_failure",
  "stdout_excerpt": "AssertionError: expected 1 but got 0",
  "stack_trace": "...",
  "commit_hash": "abc123"
}
JSON
python3 $(skill_path triage)/scripts/check_or_create.py payload.json
```

Output (new): `{"issueId": "SA-NEW", "created": true, "reason": "No matching incomplete test-failure issue found; created new."}`
Output (matched): `{"issueId": "SA-EXISTING", "created": false, "matchedId": "SA-EXISTING", "reason": "Matched existing test-failure issue by test name."}`


## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name triage --headline "<1-3 sentence headline summary>" --ac "Test failures parsed from suite output | parsed failure records | met" --ac "Critical failures triaged into work items | wl search/create results | met" --ac "Existing items linked and duplicates avoided | wl dep links | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

