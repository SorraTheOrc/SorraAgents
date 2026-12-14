# Implement SKILL.md size-reduction report

Work item: SA-0MWY541XK002SV8V (child of SA-0MWXB2WIY007JGC5, "Review all
SKILL.md files").

This report records the 2026-12 reduction of `skill/implement/SKILL.md` from a
23.7 KB brief to 13.0 KB (13,223 bytes), with the long-form detail preserved
verbatim in `docs/dev/implement-skill-reference.md`.

## Result

| Metric | Before | After | Change |
|---|---|---|---|
| Size | 23,719 B | 13,223 B | −44.2 % |
| Lines | 446 | 249 | −44.2 % |
| Target | — | `< 13 KB` (13,312 B) | met |
| `measure_context.py` `skill_implement_md` | 23,829 B | 13,223 B / ~3,306 tok | −44.2 % |
| Non-allow-listed work-item ID references | 3 (inside reference anchors) | 0 | removed |
| Relative links | 34 | 14 (all resolve) | condensed, none broken |
| Scripts changed | — | 0 | documentation only |

The committed `skill_implement_md` threshold in
`docs/dev/context-budget.thresholds.json` ratchets down to the measured body
(13,223 B), so the brief cannot silently regrow; `SKILL_IMPLEMENT_MD_CAP`
(23,950 B) remains the outer ceiling.

## What was condensed, and where the detail lives

The reference already owned most relocated prose (its "relocated SKILL.md
prose" appendix). This pass condensed the remaining brief prose to the
operational rule plus a pointer, and archived the **pre-condensation body
verbatim** in the reference's new
[pre-condensation appendix](implement-skill-reference.md#appendix--pre-condensation-implement-brief-sa-0mwy541xk002sv8v).

| Old section | Treatment |
|---|---|
| Purpose / Inputs / Outputs | Merged into one `## Purpose` paragraph plus resource links; the work-item id requirement, `<prefix>-<hash>` validation and the `intake`/`plan`/`interview` helper line are unchanged. |
| StatusLifecycle Integration | Dissolved into Step 1: claim, `in_progress` while worked, abort reset with `assignee=""`, `finish` releasing its claim, `needsProducerReview` as the only hold, and the canonical [invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant) link are kept. Script-level detail stays in the reference. |
| No-op finish | Condensed to the refusal, `no_commit_no_signal`, the produce-work default, the `start`/`finish --verification-only` opt-in and the `not-finalisable` child verdict (`.implement_state.json` kept). |
| Project-local extensions | Removed from the brief; the reference already documents `SKILL_PREFIX.md`, `SKILL_POSTFIX.md` and `ignoreDirtyPaths`. |
| Best Practices | Kept the step order, tests-first/harness guidance, background-job etiquette and gate-reason pointer. |
| Step 5 detail | Kept the mandatory worktree block, `cwd` assertion, absolute-path prohibition, isolation-doc link and `node_modules` link-farm/`npm install`/submodule warning; the `git worktree add` recipe, orphaned-branch reconciliation and shared-package build detail live in the reference. |
| Step 6.1 detail | Kept the one-session-per-child drive contract, the driver-held per-child lock, pane flags/env vars, headless fallback and report keys; the full precedence table, blocker vocabulary and failure recovery are linked in the reference. |
| Step 9 detail | Kept the finish command with `--keep-worktree`, the single bounded wait (`IMPLEMENT_FINISH_LOCK_TIMEOUT`, 15 minutes, never a retry loop), the lost-race rebuild/fail-closed rule, the `## Impact` sentence, the dev-push rule and `WORKLOG_SKIP_PRE_PUSH`, and the removal-ownership rule; the post-push parent-sync and finish-report contract stay in the reference. |

## Evidence that no functional instruction was lost

1. **Doc-consistency tests still pin the brief.** Every phrase the documentation
   suites assert against `skill/implement/SKILL.md` survives verbatim — the
   state machine wording, no-op finish contract, Step 2 ask/prohibition text,
   Step 3 debris remedy, Step 5 worktree block, Step 6.1 lock contract,
   Step 9 ownership/finish rules, the closing message and the final-step
   report wiring. Both `skill/implement/tests/` and the root
   `tests/test_implement_*.py` suites pass.
2. **Verbatim archive.** The complete pre-condensation body is appended to
   `docs/dev/implement-skill-reference.md`, so every removed sentence can be
   diffed against the new brief; the reference also retains the earlier
   relocated sections (drive recovery, pane transport, finish lock, status
   safety, recovery playbook).
3. **Operational tokens retained.** Every command an agent must type is still in
   the brief: `implement.py start|finish|drive|parent|cleanup`,
   `StatusLifecycle.update_status`, `wl ac show`, `wl reviewed`, `wl create`,
   `wl search`, `wl audit-show`, `wl comment list`, `hygiene_check.sh`,
   `run_tests.py`, `render_report.py`, the pane flags/env vars and
   `WORKLOG_SKIP_PRE_PUSH`.
4. **Links resolve.** All relative Markdown links in the new brief resolve to
   existing files (checked programmatically).
5. **No work-item IDs in the brief.** A scan for work-item ID patterns
   (`SA-0…`, `WL-0…`, `VC-0…`) returns nothing in
   `skill/implement/SKILL.md`.
6. **Linter clean.** `lint_skills.py --target skill/implement/SKILL.md --json`
   reports zero findings (no duplicates, no non-essential IDs, no workflow
   comments).
7. **Scripts untouched.** Only documentation changed; no file under
   `skill/implement/scripts/` was modified.

## Verification

- `measure_context.py --include-hidden --json` → `skill_implement_md`
  13,223 bytes.
- `lint_skills.py --target skill/implement/SKILL.md --json` → 0 findings.
- `run_tests.py --scope changed --json` → green.
- Full suite via `/skill:test` → green.
