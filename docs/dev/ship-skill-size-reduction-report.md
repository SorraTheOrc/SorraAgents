# Ship SKILL.md size-reduction report

Work item: SA-0MWY538TB002C3DA (child of SA-0MWXB2WIY007JGC5, "Review all
SKILL.md files").

This report records the 2026-12 reduction of `skill/ship/SKILL.md` from a
47 KB implementation dump to a ~25.5 KB agent-facing operational brief, and the
evidence that no functional instruction was lost.

## Result

| Metric | Before | After | Change |
|---|---|---|---|
| Size | 47,311 bytes | 25,505 bytes | −46.1 % |
| Lines | 527 | 492 | −6.6 % |
| Work-item ID references (`[A-Z]{2,6}-\d[0-9A-Z]{8,}`) | 0 | 0 | already clean |
| Backticked flags documented | 14 | 14 (SKILL.md + reference; `--scope`/`--strict` still present in commands/prose) | none lost |
| `SHIP_*`/`LLM_*`/`DEEPSEEK_*`/`RUN_TESTS_*`/`TEST_*` env vars | 14 | 14 (SKILL.md + reference) | none lost |

The < 25 KB target is met with a small margin, and the reduction exceeds the
required 20 %.

## Where the detail went

Almost all of the verbose implementation deep-dives were **already** preserved
in `docs/dev/ship-skill-reference.md` (the relocation begun by
SA-0MSLK7SAE0032V9K). The brief now keeps the operational rule, the exact
command/flag/env-var names and the exit codes, and links to the reference that
carries the full detail:

| SKILL.md section | Treatment |
|---|---|
| Purpose / When To Use | Kept the no-work-item exemption, the triggers and the distinction from post-release auto-closure (pinned by `tests/unit/test-ship-skill.mjs`). |
| Internal Scripts and Modules | Condensed to the key entry points and a reference pointer; the full per-script table stays in the reference. |
| Usage (`--refresh-audits`, `--skip-audit-remediation`, `--finish-release`) | Kept every invocation, flag and exit code; the incident narratives and provenance detail for `--finish-release` were trimmed to the operational contract. |
| Version bump evaluation | Kept the read-only preflight commands, the content-based rubric table, patch auto-proceed, the minor/major approval gate, the headless fail-closed path and the `--bump`/`--skip-checks` overrides. Long rationale stays in the reference's *Version bump evaluation*. |
| Gating (6 checks) and strict audits | Condensed each check to its rule, exit code and the exact `SHIP_AUDIT_REMEDIATION_*` bounds/freshness probe; the full per-check mechanics stay in the reference's *Audit & Producer-Review Gates*. |
| Code Freeze | Kept the marker path, write-before-gating/clear-on-every-exit contract and fail-open behaviour; the JSON schema stays in the reference. |
| Exit Codes | Kept the complete 0–14 table and the missing-script fail-fast; long per-code narratives moved to the reference's *Exit Codes*. |
| Newly-created-tag gate | Kept the snapshot/exit-14 rule and its relationship to `verifyReleaseMerge` (exit 11). |
| Release Process (steps 0–13) | Kept every step, the fatal build/type-check gate, the completion-aware PR wait and the transport-retry rule; the step-by-step implementation narratives stay in the reference's *Release Process*. |
| Discord release notification / LLM caller | Kept the config key, the private → project → global precedence, the non-blocking contract and the proxy example; the full schema/composition detail stays in the reference. |
| Test isolation, remediation sweep | Kept the mandatory boundary-injection rule and the remediation command. |
| Fallback / pre-merge checklist / policy / safety / outputs | Kept all rules and commands; only duplicated prose was removed. |

A short **"2026-12 size reduction"** note was added to both reference copies
(`docs/dev/ship-skill-reference.md` and
`skill/ship/docs/dev/ship-skill-reference.md`) pointing back to this report; a
duplicated `### Remediation sweep` heading in the reference was also removed.

## Evidence that no functional instruction was lost

1. **Flag inventory.** Every `--flag` appearing in the old SKILL.md still
   appears in the new SKILL.md plus the reference (`--scope`/`--strict` remain in
   the documented commands/prose). No release flag was dropped.
2. **Environment-variable inventory.** Every `SHIP_*`, `LLM_*`,
   `DEEPSEEK_*`, `RUN_TESTS_*` and `TEST_*` variable from the old SKILL.md is
   still present (`SHIP_AUDIT_REMEDIATION_TIMEOUT_MS`/`_BUDGET_MS`/
   `_MAX_ITEMS`, `SHIP_RELEASE_TIMEOUT_MS`, `SHIP_BUILD_SKIP`,
   `SHIP_TEST_SKIP`, `RUN_TESTS_ALLOW_REPO_OVERRIDES`, `TEST_SCOPE_SKIP`,
   `LLM_*`, `DEEPSEEK_API_KEY`, `LLM_API_KEY`).
3. **Exit codes.** The complete 0–14 table (including the reserved 5 and the
   newly-created-tag 14) is retained.
4. **Doc-contract tests.** `tests/unit/test-ship-skill.mjs` pins the required
   sections (Purpose, Release Process, scripts, Release Manager fallback), the
   work-item-exemption phrase/placement, and the reference consistency
   assertions; all still hold.
5. **skill-linter tests.** `skill/skill-linter/tests/` pass unchanged.
6. **Full project suite.** The release/dev-push gate runs the full suite on the
   merged/changed tree; a red tree is never pushed.

## Verification commands

```bash
python3 skill/test/scripts/run_tests.py --scope changed --json
python3 skill/test/scripts/run_tests.py --scope full --json
```
