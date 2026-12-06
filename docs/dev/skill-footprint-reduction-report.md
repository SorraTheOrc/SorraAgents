# SKILL.md footprint reduction — epic exit report

Epic: SA-0MWXB2WIY007JGC5 ("Review all SKILL.md files").
Exit-measurement work item: SA-0MWY5RJPA003OUQB.

This is the aggregate, final measurement of the whole SKILL.md footprint. It is
the epic's exit gate: it records the pre-change baseline, re-measures after all
reduction children completed, proves the 25 % target was met, confirms no file
grew, and shows the skill-linter was not regressed. Per-file details live in the
child reports listed at the end.

## Measurement command

Reproducible, from the repository root.

```bash
# FINAL — the committed tree (23 tracked SKILL.md files):
wc -c skill/*/SKILL.md | tail -1
wc -l skill/*/SKILL.md | tail -1

# BASELINE — the 2026-11-26 measurement point (commit 565ac2a45):
git ls-tree -r 565ac2a45 --name-only \
  | grep -E '^skill/[^/]+/SKILL\.md$' \
  | while read f; do git cat-file -s "565ac2a45:$f"; done \
  | awk '{s+=$1} END{print s}'
```

The baseline is the figure recorded at planning time: **409,607 bytes across
24 SKILL.md files** (measured 2026-11-26). Of those, 23 are tracked in git
(402,718 B) and the 24th, `skill/pane-triage/SKILL.md` (6,889 B at baseline), is
a local-only skill not yet committed to `dev`. Including it is required for a
like-for-like 24-file comparison.

## Headline result

| Scope | Baseline | Final | Change |
|---|---:|---:|---:|
| Tracked files (23, pushed to `dev`) | 402,718 B | 251,160 B | **−37.63 %** |
| Full baseline scope incl. local `pane-triage` (24) | 409,607 B | 256,780 B | **−37.31 %** |
| Tracked lines (23) | 6,210 | 4,345 | **−30.0 %** |

- 25 % target: **≤ 307,205 B**.
- Final (24-file scope): **256,780 B**, i.e. **50,425 B under the ceiling**.
- The target is met with a ~12.3 percentage-point margin.

## Per-file table

`Baseline` is the file at commit `565ac2a45` (or the documented 6,889 B for the
local-only `pane-triage`); `Final` is the current working tree. All sizes are
bytes of `skill/<name>/SKILL.md`.

| Skill | Baseline | Final | Reduction |
|---|---:|---:|---:|
| `audit` | 83,231 | 40,435 | 51.4 % |
| `ship` | 41,947 | 25,547 | 39.1 % |
| `plan` | 30,482 | 17,992 | 41.0 % |
| `test` | 28,138 | 15,446 | 45.1 % |
| `intake` | 24,478 | 18,252 | 25.4 % |
| `refactor` | 22,718 | 12,249 | 46.1 % |
| `report` | 22,536 | 13,842 | 38.6 % |
| `implement` | 22,425 | 13,223 | 41.0 % |
| `find-related` | 19,092 | 9,150 | 52.1 % |
| `standup` | 17,249 | 10,851 | 37.1 % |
| `machine-hygiene` | 13,012 | 8,298 | 36.2 % |
| `mutation-test` | 8,767 | 7,995 | 8.8 % |
| `test-churn` | 8,484 | 6,337 | 25.3 % |
| `cleanup` | 8,436 | 7,095 | 15.9 % |
| `agent-log-review` | 7,635 | 6,995 | 8.4 % |
| `resolve-pr-comments` | 7,363 | 5,952 | 19.2 % |
| `pane-triage` (local-only) | 6,889 | 5,620 | 18.4 % |
| `effort-and-risk` | 6,684 | 5,220 | 21.9 % |
| `speak` | 6,630 | 5,997 | 9.5 % |
| `interview` | 6,291 | 5,859 | 6.9 % |
| `code-review` | 5,641 | 4,660 | 17.4 % |
| `triage` | 4,451 | 3,674 | 17.5 % |
| `skill-linter` | 3,530 | 3,487 | 1.2 % |
| `author-command` | 3,498 | 2,604 | 25.6 % |
| **Total (24 files)** | **409,607** | **256,780** | **37.31 %** |
| **Tracked subtotal (23 files)** | **402,718** | **251,160** | **37.63 %** |

The large files (audit, ship, plan, test) carry the bulk of the reduction,
as intended. Smaller files that were already close to minimal changed little
(e.g. `skill-linter` −1.2 %, `mutation-test` −8.8 %); this is expected and
acceptable — the campaign target is an aggregate reduction, and per-file
reductions were only required where there was removable content.

## No file grew

Comparing every file's baseline to its final size: **no SKILL.md file is larger
than at baseline**. The largest percentage reductions are `find-related`
(−52.1 %), `audit` (−51.4 %) and `refactor` (−46.1 %); the smallest are
`skill-linter` (−1.2 %) and `agent-log-review` (−8.4 %). No growth requires
justification because there is none.

## Linter not regressed

`python3 skill/skill-linter/scripts/lint_skills.py --dry-run --json` was run
against both the baseline tree and the final tree.

| Finding kind | Baseline | Final |
|---|---:|---:|
| `nonessential_id` | 251 | 0 |
| `near_duplicate` | 278 | 5 |
| `duplicate` | 9 | 1 |
| `workflow_comment` | 1 | 1 |
| **Total** | **539** | **7** |

Every final finding is a carried-over member of a pre-existing category (by
`kind` + `path`); a set comparison shows **zero new findings**. The linter's
`EXIT_FINDINGS` (non-zero) convention is unchanged — it exits non-zero whenever
any finding remains, at baseline and at final alike. There are no new lint
errors; the residual 7 are the same pre-existing items, reduced from 539.

## Per-child evidence

Each reduction child recorded its own before/after evidence:

- [audit](audit-skill-size-reduction-report.md) — SA-0MWY532JA001UNRS
- [ship](ship-skill-size-reduction-report.md) — SA-0MWY538TB002C3DA
- plan (reference doc: [plan-skill-reference](plan-skill-reference.md)) — SA-0MWY53ENB009QBHL
- [test](test-skill-skill-md-trim-report.md) — SA-0MWY53KX1006AP8H
- [refactor](refactor-skill-size-reduction-report.md) — SA-0MWY53QKY0059DLX
- [report](report-skill-size-reduction-report.md) — SA-0MWY53WBL006J5XJ
- [implement](implement-skill-size-reduction-report.md) — SA-0MWY541XK002SV8V
- [find-related](find-related-skill-reference.md) — SA-0MWY547WQ0005NPV
- [remaining 16 files](skill-md-reduction-remaining-report.md) — SA-0MWY54ITT00409WU
- boilerplate extraction — SA-0MWY54QTA0082JQF
- work-item ID stripping — SA-0MWY55JU10086GUO

## Conclusion

The aggregate SKILL.md footprint fell from **409,607 B to 256,780 B (−37.31 %)**,
comfortably exceeding the 25 % target (≤ 307,205 B) with a 50,425 B margin. No
file grew, and the skill-linter reports no new errors (539 → 7 residual,
pre-existing findings). The epic exit criterion is satisfied.
