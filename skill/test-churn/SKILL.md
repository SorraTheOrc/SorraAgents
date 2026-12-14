---
name: test-churn
description: Analyse git history to quantify test-code rewrites and TDD value. Use when assessing test churn, test growth, or TDD ROI.
---

# Test Churn / TDD-Value Analysis

Quantify how often test code is **rewritten** rather than extended, and turn
that into reproducible TDD-ROI evidence for any git repository.

## Purpose

The skill answers a single question with evidence: do the tests in this
project survive feature evolution, or are they rewritten almost as often as
they are written? It reads a project's git history, classifies every test-file
change (added / modified / deleted / renamed), and reports a documented
rewrite ratio plus supporting churn metrics. It is read-only against the
analysed repository and never requires per-project code changes.

## Outputs

The entry point writes two deterministic artefacts to the chosen output
directory (default: the project root):

- `test_churn_report.md` — self-contained human report: scope, definitions,
  limitations, corrected metrics and a TDD-value assessment.
- `test_churn_data.json` — the same analysis, machine-readable.

## Workflow

1. Run the analyser against the project root. Resolve the skill directory at
   runtime; never assume a fixed repository layout:

   ```bash
   python3 "$(skill_path test-churn)/scripts/test_churn_analysis.py" \
       --project-root /path/to/repo \
       --output-dir /tmp/test-churn
   ```

2. Read `test_churn_report.md`. The two headline numbers are the rewrite ratio
   over **modified test files only** and the variant **including new test
   files**; both denominators are documented in the report.
3. Use `test_churn_data.json` when the numbers must feed another tool or a
   time series.

### Options

| Option | Meaning |
|---|---|
| `project_root` (positional) / `--project-root` | Repository to analyse. |
| `--branch` | Mainline branch (default: `dev`, then `main`, `master`, `HEAD`). |
| `--output-dir` | Where to write the two artefacts (default: project root). |
| `--format {md,json,both}` | Which artefacts to write (default: `both`). |
| `--since`, `--max-commits` | Bound a large history (performance). |
| `--config` | JSON file overriding test/source classification rules. |
| `--stdout` | Also print the Markdown report. |

### Corrected metrics

The analyser implements the corrected methodology re-homed from ContextHub:
real git `--name-status` (A/M/D/R/T) with rename detection; two documented
rewrite-ratio denominators (modified-only, and including new files); temporal
trends counting **distinct** feature commits; whole-file deletions accounted
for across all history; domain churn counting each file once; and a
consolidated **test-growth metric** trended per calendar quarter. Detail:
[docs/dev/test-churn-skill-reference.md](../../docs/dev/test-churn-skill-reference.md#corrected-methodology).

## Test growth metric

Section 3 of the report (and the `growth_metrics` JSON block) gives tests
**added**, **deleted** and **modified** across the whole analysed history, and
**net growth** (`added − deleted`). File counts count *change events*; line
counts accumulate real numstat figures. Section 4 trends the same figures per
calendar quarter (`YYYY-QN`). A positive net-growth quarter over quarter, or
areas where additions far outstrip deletions, signals a suite growing without
bound. See
[docs/dev/test-churn-skill-reference.md](../../docs/dev/test-churn-skill-reference.md#growth-metric--mapping-and-semantics).

## Pruning review workflow

When net growth shows a suite growing without manifest benefit, prune tests
that **no longer map to observable behaviour** using the repeatable workflow in
[docs/dev/test-churn-skill-reference.md](../../docs/dev/test-churn-skill-reference.md#pruning-review-workflow)
(applying the anti-pattern checklist in
[`../shared/test-writing-guidelines.md`](../shared/test-writing-guidelines.md)).
Locate the signal, inspect candidates, verify against observable behaviour,
then prune and record the removal in a Worklog item — the pruning pass is a
tracked change, not an ad hoc edit.

**Pruning criteria are conservative:** when in doubt, keep the test and file a
work item instead. Removing a useful test is a regression; keeping a dead one
only costs runtime. Pruning is deliberately higher-risk than measuring, so it
is tracked as a follow-on work item rather than bundled into a metrics change.

## Definitions

- **Rewrite** — a modified/renamed test file with both additions and
  deletions (existing test lines replaced).
- **New test file** — a test file added (git status `A`).
- **Deleted test file** — a test file removed wholesale (git status `D`).
- **Net growth** — files/lines of tests added minus files/lines deleted over
  the whole analysed history; file counts count change events.
- **Calendar quarter** — a `YYYY-QN` grouping derived from a commit's date.
- **Feature commit** — a commit that changes at least one source file.

## Limitations

- Branch-scoped: only the selected mainline is analysed; other branches and
  uncommitted work are ignored.
- Git cannot prove test-first ordering; the co-evolution metric is descriptive.
- Test/source classification uses configurable, language-neutral defaults;
  pass `--config` to match unusual layouts.
- A rewrite can reflect a legitimate interface change, not only poor test
  design.
- Growth file counts count change events (a delete-and-re-add of the same path
  is one deletion and one addition), and are bounded by rename-detection
  heuristics.

## Configuration

`--config` accepts a JSON object merging over `ChurnConfig` defaults:
`test_filename_patterns`, `test_dir_segments`, `code_extensions`,
`excluded_segments` and `area_rules`. No project-specific paths are built in.

## Reference

See [docs/dev/test-churn-skill-reference.md](../../docs/dev/test-churn-skill-reference.md)
for the metric definitions, migration provenance and worked examples.

When inspecting git/log artefacts, follow the shared
[tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB
per result.

## Tests

Unit and end-to-end tests live under `tests/` in this skill directory.
Agent test execution must go through the test skill (`/skill:test`) —
the Test execution policy in AGENTS_GLOBAL.md prohibits direct
`pytest` invocations.
