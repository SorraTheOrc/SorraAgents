# Find-related skill reference

Work item: SA-0MWY745L0004MERP (child of SA-0MWXB2WIY007JGC5).

> **Tool output:** follow the shared [tool-output budget](../../skill/shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

This reference documents the find-related skill's version history, design
rationale, and measured performance data — information that would bloat the
SKILL.md (current ~18 KB) without changing what an agent must do. The SKILL.md
itself cites the key constants and logic; the reference fills in the "why" and
the numbers.

## Version history

### v5 — concurrent search fan-out (SA-0MWY55JU10086GUO)

- **Concurrent search fan-out:** the bounded per-keyword `wl search` batch
  now runs through a `ThreadPoolExecutor` capped at `MAX_SEARCH_WORKERS`
  (8). Independent searches overlap, so the phase costs ~the slowest single
  query instead of the sum of all of them (measured on a loaded host: 30.5s
  of query time in a 4.9s wall clock, 8 queries in flight). Results are
  still aggregated in **keyword order**, so ranking stays deterministic.
- **Repo scan and probe overlapped:** the repository scan and the Worklog
  search phase run in parallel (`collect_results`), and the semantic probe
  starts before the `wl show` fetch (`fetch_with_probe`) — so neither adds
  to the critical path.
- **Resilience:** a keyword whose search raises yields no results for that
  keyword instead of aborting the batch.

Measured (v5): end-to-end on the reference item (8 keywords): 3.72s /
4.09s / 4.43s (store snapshot, removing cross-agent contention). Fan-out:
`search_wall=4.89s sum_of_query_durations=30.51s`.

### v4 — keyword relevance (SA-0MWY54QTA0082JQF)

- **Title weighting:** a title occurrence weighs `TITLE_WEIGHT` (3) body
  occurrences — a zero-subprocess-cost IDF proxy.
- **Project-generic suppression:** `PROJECT_STOP_WORDS` drops scaffold terms
  ("work", "item", "report", "review", "skill", "related", "find", …).
- **Result ranking fixed:** items ranked by descending distinct-keyword match
  count, then ascending best `score` (more negative = better). The old code
  sorted *descending* score, surfacing score-0 (worst) items first.
- **Self-item excluded** during aggregation so it never consumes a capped slot.
- **No minimum-relevance threshold:** the soft top-3 cap (`MAX_WORK_ITEM_RESULTS`)
  is retained.

### v3 — speed & value (SA-0MNCDAQ8W008KOG9)

- **Bounded worklog search:** only the top `MAX_SEARCH_KEYWORDS` (8)
  frequency-ranked keywords are queried. This capped the v2 per-keyword
  fan-out (523 spawns on the polluted review item → 8).
- **Feedback loop closed:** keyword extraction strips the automated-report
  section and drops numeric-only tokens; report tokens never become keywords.
- **Repo scan noise removed:** `.worklog`, `.pi`, and cache dirs excluded.
- **Idempotency fix:** report sections end at `\n##` not followed by `#`.

Full analysis: `docs/dev/find-related-v3-analysis.md`.

### v2 — scoring and ranking

- **Semantic search integration:** probes `wl search --semantic` availability.
- **Work item ranking:** ranked by `score` field, capped at
  `MAX_WORK_ITEM_RESULTS`.
- **Configurable limits:** `MAX_WORK_ITEM_RESULTS` and `MAX_REPO_FILE_RESULTS`
  are Python constants.
- **Bug fix:** `run_wl_search` correctly parses the `workItems` key.
