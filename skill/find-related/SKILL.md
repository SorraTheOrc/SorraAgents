---
name: find-related
disable-model-invocation: true
description: "Find related work for a Worklog item; generate an auditable report. Use when discovering related work."
---

## Purpose

Discover related work for a work item via Worklog search and file inspection, and optionally generate a "Related work (automated report)" section.

> **Tool output:** follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## When to use

- Before planning or implementing: gather evidence of related/precedent work
- During intake: augment context with automated report
- When asked "what's related?" or "has this been done before?"

## Decision logic

1. Fetch item: `wl show <id> --json`
2. Derive keywords from title/description: stop words excluded, 3+ chars, numeric-only tokens dropped; the automated-report section is stripped first so report tokens never feed back. Ordered by **descending weight**, where a title occurrence weighs `TITLE_WEIGHT` (3) body occurrences, so the top-k terms are the item's compressed subject.
3. Suppress **project-generic scaffold terms** — `PROJECT_STOP_WORDS` ("work", "item", "report", "review", "skill", "related", "find", …) — so a capped sweep never spends a slot on a term that matches most of the corpus.
4. Probe `wl search --semantic` — use hybrid ranking if available.
5. **Cap** search to the top `MAX_SEARCH_KEYWORDS` weighted keywords, one `wl search` subprocess each, **run concurrently** via a bounded thread pool (`MAX_SEARCH_WORKERS`). Aggregated in keyword order so ranking stays deterministic.
6. **Rank** work items by descending **distinct-keyword match count**, then ascending best `score` (more negative = better — matching wl's own best-first ordering), then id.
7. Search repo files (`.md`, `.py`, `.js`, `.mjs`, `.txt`, excluding `.git`, `.worklog`, `node_modules`; the main checkout is authoritative). Runs **in parallel with** the Worklog search phase.
8. **Rank** repo files by distinct keyword match count, cap at `MAX_REPO_FILE_RESULTS`.
9. Filter out the current work item during aggregation so it never occupies a capped slot.
10. Generate report under "## Related work (automated report)".
11. Update item description (replace the existing automated report section **including its `###` sub-headings**, preserving manual content).
12. Return JSON summary.

**Policy**: Conservative — prefer false negatives over false positives. Only include truly related items.

### Ranking heuristics

| Section | Heuristic |
|---------|-----------|
| Keyword selection | `TITLE_WEIGHT * title_occurrences + body_occurrences` (descending); `PROJECT_STOP_WORDS` excluded; ties alphabetical. |
| Work items | Distinct keyword match count (descending), then ascending best `score` (more negative = better), then id. Unscored items last. |
| Repo files | Distinct keyword match count (descending); ties alphabetical. |

### Configurable limits

| Constant | Default | Description |
|----------|---------|-------------|
| `MAX_WORK_ITEM_RESULTS` | 3 | Maximum related work items shown (soft limit). |
| `MAX_REPO_FILE_RESULTS` | 3 | Maximum repo file matches shown (soft limit). |
| `MAX_KEYWORDS_PER_FILE` | 5 | Max matched keywords per repo file, with a `(+N more)` marker (keeps descriptions/prompts compact). |
| `MAX_SEARCH_KEYWORDS` | 8 | Max keywords fed to Worklog search; bounds the subprocess fan-out while preserving per-keyword recall. |
| `MAX_SEARCH_WORKERS` | 8 | Max concurrent `wl search` subprocesses. Independent, latency-bound searches overlap for ~the slowest single call. |
| `TITLE_WEIGHT` | 3 | Weight of one title occurrence relative to one body occurrence; set to `1` for frequency-only ordering. |
| `PROJECT_STOP_WORDS` | see source | Scaffold terms suppressed in addition to general English `STOP_WORDS`; documented per-term in `find_related.py`. |

### Prompt-size management

The related-work section is deliberately **compact**: keyword word-lists per repo file are capped at `MAX_KEYWORDS_PER_FILE` (default 5) with a `(+N more)` marker. The **full** (untruncated) report — every matched keyword — is persisted to `.worklog/tmp/find-related-full-<id>.md` on every run, so no data is lost even though the description carries only the summary. The sidecar path is returned in JSON as `fullReportPath`.

## Inputs / Outputs

**Input**: work-item id (required)

**Output**: JSON with keys `found`, `addedIds`, `reportInserted`, `updatedDescription`

## Status management

Status transitions are handled **automatically** by the `StatusLifecycle` context manager from `../shared/status_lifecycle.py`:

- **On entry:** status is set to `in_progress` (original value captured).
- **On success / exception:** original status is restored (`restore_on_exit=True` — this read-only skill never advances the item to `completed`).

Stage is NOT modified. The item is never left in `in_progress` when the script exits.

> The script probes semantic search availability and auto-detects the correct `wl search` response format. No manual configuration needed.

## Worklog resolution

`find_related.py` pins the target worklog store from the work-item id and injects the resolved `--worklog-dir` into **every** `wl` subprocess call via the shared resolution in `../shared/status_lifecycle.py`:

1. **Explicit `--worklog-dir` value** (CLI flag / caller).
2. **Prefix-to-sibling scan** — the id prefix is matched against sibling projects' `config.yaml` so a non-SorraAgents item resolves to its own store even from the framework repo.
3. **cwd chain** — `<cwd>/.worklog`, git root, nearest initialized ancestor.
4. **No flag** — `wl` resolves from cwd (failures surface real error detail).

Search and the semantic probe carry no work-item id of their own, so their store is pinned from the item being analysed (`_wl_flags_for`). See `docs/dev/worklog-sync.md` for the shared resolution order.

## Script

`$(skill_path find-related)/scripts/find_related.py` (Python 3.8+, `wl` CLI required).

### Usage

```bash
python3 $(skill_path find-related)/scripts/find_related.py --work-item-id <id> [--json] [--verbose] [--repo-path <path>]
```

### Arguments

| Argument | Required | Default | Description |
|----------|----------|---------|-------------|
| `--work-item-id` | Yes | — | Work item to search. |
| `--verbose` | No | false | Debug output to stderr. |
| `--json` | No | false | JSON output. |
| `--repo-path` | No | auto | Repository root. Defaults to the analysed item's own project; falls back to the framework repo. An explicit path always overrides. |

### Output (default)

```
Work item: <id> | Related: 3 | Repo matches: 2 | Added IDs: REL-001, REL-002
```

### Output (JSON)

```json
{"workItemId": "<id>", "found": true, "addedIds": [...], "reportInserted": true, "keywords": [...], "relatedItemCount": 3, "repoMatchCount": 2, "fullReportPath": ".worklog/tmp/find-related-full-<id>.md"}
```

`fullReportPath` points at the persisted full report; `null` if sidecar persistence failed (best-effort).

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Error |

### Runtime expectations

Typical runs finish in **~2–4s**, inside the skill's <5s target. The cost model is dominated by per-subprocess latency, not algorithmic complexity: the per-keyword search fan-out runs concurrently, the repo scan overlaps the search phase, and the semantic probe overlaps the `wl show` fetch. Keyword extraction never reads the skill's own report and is weight-ranked, so re-runs do not grow slower. See [find-related-skill-reference.md](../../docs/dev/find-related-skill-reference.md) for measured timings and version history.

### Idempotency

Safe to re-run: ALL prior automated report sections are removed before the new one is inserted (duplicates never accumulate). Section boundaries are detected at `\n##` **not followed by `#`**, so the report's own `###` sub-headings are replaced instead of orphaned or stacked. Manual "Related work" sections (without the automated marker) are preserved.

### Design

Fully offline (local `wl` + filesystem). Conservative keyword matching. Scans `.md`, `.py`, `.js`, `.mjs`, `.txt` files only.

## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name find-related --headline "<1-3 sentence headline summary>" --ac "Related-work searched — keywords derived from title/description | wl search results | met" --ac "Work-item and repository file searches performed | search reports | met" --ac "Related-work summary compiled and presented | summary in final response | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```
