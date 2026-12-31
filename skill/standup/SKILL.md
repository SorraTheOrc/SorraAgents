---
name: standup
description: "Generate a standup meeting report focused on work items in the queue. Use when asked for a standup report, daily standup, or team status."
disable-model-invocation: true
---

# Standup Skill

Produce a concise standup report in the **first person**, written to be read aloud by a TTS engine — three questions, clustered into categories, under 2 minutes.
The script is the deterministic data layer; **you, the invoking agent, cluster
and render** the narrative from its structured JSON.
Source of truth for "most important item" is the **Herdr selection list**: `fetcher.ts:fetchNextItems` → `smart-selection.ts:selectWorkItems`
→ `grouping.ts:regroupWorkItems`. The downtime dispatcher consumes the same list head
by construction — no second ranking.

## When to Use

Daily standup meetings, or when asked for a standup report or team status.

> **Tool output:** follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## Invocation

```bash
python3 $(skill_path standup)/scripts/generate_standup.py [--json] [--count N] [--verbose] [--output-path <path>] [--startTime <ISO>] [--duration <hours>] [--worklog-dir <path>] [--no-sync] [--no-commit] [--commit-report <path>]
```

Key flags: `--json` (structured data for agent rendering, to stdout), `--count N`
(Herdr browse window, default 20), `--output-path <path>` (default dated file
`./standups/YYYY_MM_DD.md`), `--worklog-dir <path>` / `WL_WORKLOG_DIR` (pin the
store so the report works from any directory), `--no-sync` and `--no-commit`
(offline/deterministic runs), `--commit-report <path>` (persist an
agent-clustered report file with the shared commit helper). Default window: **24 h from 06:00 the previous
day**; override with `--startTime` / `--duration`. The full flag table, the
sync-first and commit-and-push behaviour, and the opt-in `STANDUP_PODCAST`
post-step are documented in
[docs/dev/standup-skill-reference.md](../../docs/dev/standup-skill-reference.md).

## Report Rendering

The report is **rendered by you, the invoking agent — not by the script**. The
script is the deterministic data layer: it fetches, windows, selects and emits
the items as structured JSON. You cluster those items into categories chosen at
report time and write the prose. That keeps the data layer testable and the
narrative readable aloud.

### 1. Fetch the structured data

```bash
python3 $(skill_path standup)/scripts/generate_standup.py --json
```

Each section arrives as its own array — `yesterday_items`,
`today_critical_items`, `today_additional_items`, `regressions_items` — plus
`blockers_tts` for blockers and `project_name` / `window` for the header. Every
item carries `title`, `impact` (empty when the item has no `## Impact`
section), `status` and `priority`; `id` exists for your own bookkeeping only and
must never reach the rendered report. The pre-formatted `*_tts` arrays give the
same per-item sentences already impact-first, ID-free and sanitised for speech —
use them when you do not need to re-derive a sentence.

### 2. Cluster each section independently

- Each section is clustered **on its own**: the categories you choose for
  "Yesterday I completed work on…" say nothing about those for "Open critical
  items" or "Blockers". Never pick one taxonomy for the whole report.
- Category labels are **free-form, chosen at report time** from the items
  actually present (for example "Scheduling fairness", "Crash resilience",
  "Review queue ergonomics"). There is no fixed taxonomy and no approved list.
- Use as many categories as the items genuinely fall into — normally one to
  three per section. A section holding a single item needs no label at all.
- Group by the user-visible theme the operator cares about, not by technical
  module: the report says where progress happened and what it means for them.

### 3. One paragraph per category, one sentence per item

- Render each category as **one paragraph** of spoken prose that opens with a
  short spoken label, e.g. "On scheduling fairness, …". No bullets, no nested
  lists, no tables in the rendered report.
- Each item contributes exactly **one sentence** inside that paragraph.
- That sentence is the item's `## Impact` sentence when present; otherwise fall
  back to the established `Title — user story` phrasing taken from the item's
  description (the script's `*_tts` lines already apply both rules). An item
  with an Impact sentence is never described by its technical "what was built"
  summary.
- Trim a multi-sentence Impact to its first sentence so the read budget holds.

### 4. Keep the fixed section order

```markdown
## <project_name> Standup Report (5th September 2026)

### Yesterday I completed work on...

### Open critical items

### Additional focus items for today

### Regressions

### Blockers
```

Keep every heading even when a section is empty, and say so in one spoken line:
"Nothing completed in this window.", "No open critical items.", "No additional
focus items scheduled.", "No regressions — no items slipped back from
completed." or "No immediate blockers." Never drop, merge or reorder sections.

### 5. Speech rules (non-negotiable)

- **No work item IDs anywhere** in the rendered report — no `(WL-…)` or
  `(SA-…)`, no ID brackets, backticks or underscores in spoken lines.
- **First person**: "Yesterday I completed…", "My focus today is…".
- **Spoken dates and times**: "5th September 2026", "6:00 am" — never ISO
  timestamps.
- **Under 2 minutes** read aloud: one sentence per item and tight paragraphs.
  If the report runs long, cut adjectives — never items or their impact.
- **Report only**: no preamble, no postamble, no explanation of the clustering.

### 6. Persisting the report

The script's own markdown rendering (`format_report`) remains the deterministic
fallback for scheduled, non-agent runs: it writes the dated file
(`standups/YYYY_MM_DD.md`, or `--output-path`) and commits and pushes it. When
your clustered rendering is the versioned report, write it to that same dated
path and persist it with the shared helper — **never hand-roll `git add` /
`git commit`**:

```bash
python3 $(skill_path standup)/scripts/generate_standup.py --commit-report standups/YYYY_MM_DD.md
```

The helper commits only that file and pushes it, is non-fatal (warnings to
stderr, exit code unchanged), and is atomic: on the main checkout's `dev` — where
the published-tip pre-commit guard refuses a direct commit — it commits through
a temporary linked worktree and pushes `HEAD:dev`, then removes the worktree, so
the main checkout is never left staged or untracked. Every failure path rolls
the staging back, removes a report the run created and warns with the recovery
command. `--json` to stdout writes no file and performs no commit.

Because your rendering — not the script — writes the file, the automatic
podcast post-step does **not** fire on this path. When `STANDUP_PODCAST=1` is
set, publish explicitly after committing the clustered report:

```bash
cd "${CONTENT_CREATOR_ROOT:-$HOME/projects/ContentCreator}"
bash scripts/standup-podcast.sh \
    --project <slug> --project-name <Project> --report <path you just committed>
```

This mirrors what the script's own post-step does; it is non-fatal and
idempotent in the same way (see
[docs/dev/standup-skill-reference.md](../../docs/dev/standup-skill-reference.md#podcast-publication-post-step)).

The project name in the header is resolved by the shared
`skill.shared.project_name.resolve_project_name()` helper: it reads
`projectName` from `<worklog_dir>/config.yaml` (honouring
`--worklog-dir` / `WL_WORKLOG_DIR`), falls back to the `.worklog` parent
directory name, then the current working directory name. The JSON output of
generate_report() also carries a `project_name` field for downstream consumers.

Today's focus list includes **all** open critical items (regardless of count) plus additional non-critical items to reach **5 total** where possible. If 5 or more critical items are open, no additional items are shown.

## Rules

1. **Scope**: Only items in the Herdr selection list. Items not in the Herdr window are excluded unless mentioned as blockers. No fallback ranking — if the Herdr window is empty, today is empty.
2. **Herdr list is sole ranking path**: `fetchNextItems` (`wl next -n N` merged with `wl list --priority critical --root-only` and `wl list --status completed --stage in_review --root-only`, then `selectWorkItems` + `regroupWorkItems`) is the only ordering. Safety gates (code-freeze, dispatched-marker, single-flight/CAS) are filters on that sequence, never a competing rank. Do not add or fall back to a separate `wl next` tier ordering.
3. **First person**: The report speaks as "I" — e.g. "Yesterday I completed...", "My focus today is...".
4. **TTS-friendly prose**: Dates as "5th September 2026" and times as "6:00 am", never "2026-09-05 06:00". Render grouped paragraphs rather than bullets, and keep IDs, brackets, backticks and underscores out of every spoken line.
5. **Selection cap**: Always include every open critical item; fill remaining slots with the Herdr-ordered non-critical items up to 5 total.
6. **User stories first**: Focus on the *what* and *why*, not the *how*. Prefer each item's `## Impact` sentence, falling back to its user story, and translate technical work into user value.
7. **Concise**: One sentence per item, one paragraph per category. 2 minutes reading time max. Head-of-list first.
8. **Honest**: Incomplete work should be stated. Blockers should be explicit.
9. **Template only**: Output only the report defined in Report Rendering — no preamble, no postamble, no explanatory text before or after the report.

## Data Sources

```bash
python3 $(skill_path standup)/scripts/generate_standup.py --json   # Structured data for agent rendering
wl dep list <id> --json   # Check for blocking dependencies
```

Run from any directory by pinning the worklog:
`python3 $(skill_path standup)/scripts/generate_standup.py --worklog-dir /path/to/project/.worklog`
(or `WL_WORKLOG_DIR=... `). A bare project root is normalized to
`/path/to/project/.worklog`. The `--json` payload is the whole data contract
(one item array per section, `blockers_tts`, pre-formatted `*_tts` lines,
`project_name`/`window`); the payload fields and selection internals are
documented in
[docs/dev/standup-skill-reference.md](../../docs/dev/standup-skill-reference.md).

## Example

```markdown
## Sorra Agents Standup Report (5th September 2026)

### Yesterday I completed work on...

On scheduling fairness, I made round-robin work scheduling the default, so no single project monopolises my agent attention.

On how I hear about progress, I reworked the standup summary so it leads with what each change gave users.

### Open critical items

On keeping automated work moving, I stopped finished critical work from competing with urgent open items, so the priority I see matches the work that actually runs.

### Additional focus items for today

On the review queue, I am sorting in-review items so the queue is easier to scan.

On keeping crashes visible, I am making crash reporting automatic so recurring crashes surface promptly.

On working across authors, I am replacing the binary author identity gate so sync works whatever author committed.

### Regressions

No regressions — no items slipped back from completed.

### Blockers

No immediate blockers.
```
