# Audit SKILL.md size-reduction report

Work item: SA-0MWY532JA001UNRS (child of SA-0MWXB2WIY007JGC5, "Review all
SKILL.md files").

This report records the 2026-12 reduction of `skill/audit/SKILL.md` from a
83 KB implementation dump to a sub-50 KB agent-facing operational brief, and
the evidence that no functional instruction was lost.

## Result

| Metric | Before | After | Change |
|---|---|---|---|
| Size | 83,745 bytes | 40,435 bytes | −51.7 % |
| Lines | 517 | 333 | −35.6 % |
| Work-item ID references (`[A-Z]{2,6}-\d[0-9A-Z]{8,}`) | 0 | 0 | already clean |
| Backticked flags documented | 71 | 71 (SKILL.md + reference) | none lost |
| Backticked `AUDIT_*`/`TEST_*` env vars | 37 | 37 (SKILL.md + reference) | none lost |

The 50 KB target is met with a ~9.5 KB margin, and the reduction exceeds the
required 20 %.

## Where the detail went

Almost all of the verbose implementation deep-dives were **already** preserved
in `docs/dev/audit-skill-reference.md` (the relocation begun by
SA-0MSLK7SAE0032V9K). The brief now keeps the operational rule and links to the
reference section that carries the full detail:

| SKILL.md section | Treatment |
|---|---|
| Status Lifecycle | Condensed to the transition rules, assignee release, verified transitions, race-safe restore, abort recovery, dry-run freshness and descendant cascade; long rationale moved to the reference sections *Producer-review flag lifecycle*, *Race-safe lifecycle restore*, *Abort-recovery state file*, *Descendant cascade*. |
| Child-exemption snapshot | Kept as a short contract paragraph; the failure narrative was removed. |
| Launch Context and Per-Audit Scope | Condensed to ownership/FILE SCOPE/child-persistence rules, git scope and `--code-root`; the reference keeps *Pre-flight affirmation guard*, *Phase 1 merge gate* and *Explicit code-repository root*. |
| Monitored Run Execution | Kept the launch → monitor → abort summary (including the required failure-notice/operator-report fields) and the in-process safeguard bullets; the full contract remains in the reference's *Monitored Run Execution*. |
| Child audits in the main LLM slot | Kept the execution contract, resume cycle and unserviced-child diagnostics; implementation detail remains in the reference. |
| Freshness Gate | Kept the schema set, both marker lines, advisory status, time gate, fail-open and mode strength; wording trimmed. |
| Test Failure Modes | Condensed to the two modes and fail-closed rules. |
| Two-Phase Audit Pipeline | Kept the pipeline, decision gate, merge gate outcome, false-positive screen, low-risk exception, verdict and ready-to-close criteria; merge-gate mechanics remain in the reference. |
| Scripts | Kept the runner/persister flags, checkpoints, batch drain, cache/F3 verification, F2 extension, herdr evidence, context reduction and session tracing; the long per-feature narratives were trimmed to one paragraph each. |
| Guidance for models / Persistence / Failure notice | Kept the mandatory rules and ordering contract; duplicated prose removed. |

A small **"Relocated from SKILL.md (SA-0MWY532JA001UNRS)"** section was appended
to `docs/dev/audit-skill-reference.md` for the few notes that were only in the
old SKILL.md: verified terminal transitions, the persistence ordering contract,
the candidate-false-positive chore markers, the F2 `suiteCommands` shape, and
the separate-process child parsing diagnostics.

## Evidence that no functional instruction was lost

1. **Flag and environment-variable inventory.** Every `--flag` (71) and every
   `AUDIT_*`/`TEST_*` environment variable (37) appearing in the old SKILL.md
   still appears in the new SKILL.md plus the reference doc.
2. **Doc-contract tests.** The audit test group
   (`skill/audit/tests/`, 1,853 passing, 2 environment-gated skips) pins the
   documented contract: required sections, flags, error strings, report format,
   lifecycle wording, freshness markers, safety rules and path resolution.
3. **Full project suite.** A full run of `run_tests.py --scope full --type full`
   passed with 0 failures, covering the skill-linter doc contracts, the global
   SKILL.md path/convention tests and the cross-document consistency tests.
4. **Work-item ID cleanup.** The audit SKILL.md contains zero
   `[A-Z]{2,6}-\d[0-9A-Z]{8,}` work-item references; the only IDs present are
   generic examples (`SA-123`), which are not traceability noise.

## Verification commands

```bash
python3 skill/test/scripts/run_tests.py --group audit
python3 skill/test/scripts/run_tests.py --scope full --type full
```
