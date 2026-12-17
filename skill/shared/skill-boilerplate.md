# Skill boilerplate

Canonical, single-copy boilerplate that every work-item skill used to repeat
inline. A skill **references** this page instead of carrying its own copy of
the paragraphs; only what is genuinely skill-specific (the skill name and its
own session acceptance criteria) stays in the `SKILL.md`.

**Single source of truth** — delivered by SA-0MWY54QTA0082JQF (parent
SA-0MWXB2WIY007JGC5) after `skill/skill-linter/` reported the
near-duplicate sections.

## Standardized end-of-session report

Every work-item skill ends with a `## Final step: standardized end-of-session
report` section. That section supplies only `--skill-name` and this skill
session's own `--ac` lines; the invocation contract below is shared and is not
repeated per skill.

**Path resolution (read first).** `$(skill_path report)` is resolved at
runtime by the **`skill_path` shell shim** (installed at
`~/.pi/agent/bin/skill_path`, first on PATH). When pasting a block into a bash
command the shim resolves it to the absolute skill directory, from any CWD.
The shim mirrors the pi `skill_path` tool's search order
(`~/.pi/agent/skills/<name>`, then `<cwd>/.pi/skills/<name>/`).

> ⚠️ **Do NOT** "resolve via the skill_path tool" separately and then paste
> the literal `$(skill_path report)` into bash — the shim handles it
> automatically (SA-0MT7U3NCB000T1SR).

Template — replace `<skill-name>` and the placeholder `--ac` lines with the
concrete deliverables the calling skill session produced:

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> \
  --skill-name <skill-name> \
  --headline "<1-3 sentence headline summary>" \
  --ac "<skill-session deliverable>|<verification metric>|met" \
  --ac "<skill-session deliverable>|<verification metric>|met" \
  --ac "<skill-session deliverable>|<verification metric>|met" \
  [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] \
  [--notes "<freeform context/caveats/assumptions>"] \
  [--next-action <review|plan|implement|...>] \
  [--use-case "<use-case string>"] \
  [--user-facing-changes "<what the end user will see, and why>"] \
  [--ac-table]
```

Rules for callers:

1. **AC verdicts come from the calling skill's own evaluation** — the
   renderer never guesses them; pass one `--ac` per criterion.
2. **Skill-session ACs, not work-item ACs.** The `--ac` table records the
   **skill session's** own success criteria (brief drafted, children created,
   build green, audit performed). **Work-item feature ACs** belong in the
   **Use Cases** section (SA-0MTQY7YM5009J6QR); passing them (unmet until the
   feature is built) renders a completed session as "Not ready to ship".
   `--ac-table` is the one exception: it renders the work item's AC rows in a
   separate advisory section without touching the session verdict.
3. **Meta-data is rendered by the script** from live `wl show --json`; the
   caller supplies prose only. `--producer-actions` carries **blocking,
   current-stage** actions only — omit it (or pass `None needed`) when the
   next step is just the next workflow phase.
4. Run it as the **final step**, after all status/stage transitions, so the
   meta-data reflects the end-of-session state.
5. **User-facing changes.** `--user-facing-changes` states what the end user
   will see (and why) after the work, rendered as an advisory
   `## User Facing Changes` section between the headline and the AC table —
   it never affects the session verdict. When omitted, the renderer falls
   back to the work item's `## Impact` description section; when neither
   exists the section is omitted entirely (no empty heading). Omit the flag
   for purely internal work and let the fallback say so — do not invent text.

**Visibility guarantee.** The script prints the report to stdout — paste it verbatim into
your final response, so the operator sees the report itself (not just the tool
call). Do NOT re-summarise the report in a different format — the report is the
summary. **End-of-session ordering (marker last):** after the pasted report,
emit the `<work-item-id>: <one-line summary>` line, then — for a terminal
session — emit `</end_session>` on its own line as the **very last line of your
final message, with nothing after it**. The marker is emitted by the agent as
the last line, not by the tool output; no text may follow it. A session that
ends with questions for the operator does not emit the marker.

Renderer detail that only the helper needs (colour/icon vocabulary, pane-title
status derivation) lives in [`../report/SKILL.md`](../report/SKILL.md) and its
deep reference
[`../../docs/dev/report-skill-reference.md`](../../docs/dev/report-skill-reference.md).

## Tool-output budget reminder

Size before you read: project generated artefacts with `jq` rather than `cat`,
cap searches (`rg -m`, `-A`), read with `offset`/`limit`, and keep each tool
result near 10 KB. The canonical rule set and worked examples live in
[`tool-output-budget.md`](tool-output-budget.md) — every skill follows it.

## Background job etiquette reminder

Long-running work follows **launch → prepare other work → one
completion-driven wait with progress → collect**: launch detached with a
tailable log, never idle-sleep, wait once via
[`wait_for_job.py`](wait_for_job.py), then collect from the log/exit code. The
canonical pattern lives in
[`background-job-etiquette.md`](background-job-etiquette.md).
