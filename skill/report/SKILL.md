---
name: report
disable-model-invocation: true
description: "Render canonical end-of-session reports: standardized format, deterministic Meta-Data, ContextHub icons. Use when ending a session."
---

# Report

## Purpose

Define the end-of-session summary every work-item skill produces: one quickly
scannable report showing what was done, which session acceptance criteria were
met, the work item's state, and what (if anything) the producer must do next.

This is a **helper skill**: it defines the canonical report format and provides
a deterministic metadata renderer. Other skills (intake, plan, implement,
audit, ship, …) call it as their **final step**. It does not replace a skill's
own workflow or status-lifecycle management.

Long-form detail — layout rationale, colour precedence, producer-action
examples, pane-title derivation and the renderer API — lives in
[docs/dev/report-skill-reference.md](../../docs/dev/report-skill-reference.md).

## When to use

- **Always at the end of a work-item skill session** — the report drives the
  skill's final response (paste it verbatim; never leave it only as tool
  output), followed by the summary line and `</end_session>` as the last line.
- When a producer asks "what happened in that session?" — the report is the
  single place to look.

## The canonical report template

Exact section order (do not reorder, do not rename):

```markdown
# Completed <skill_name>

**<title>** (<id>)

## Use Cases

- <use-case-1>
- <use-case-2>

<headline summary — 1-3 sentences, prose>

## User Facing Changes

<what the end user will see, and why — optional>

## Acceptance Criteria

| AC# | Description | Metric | Verdict |
|-----|-------------|--------|---------|
| 1 | <Description> | <Metric> | met |
| 2 | <Description> | <Metric> | unmet |

## Meta-Data

- Type: <icon> <text>
- Priority: <icon> <text>
- Status: <icon> <text>
- Stage: <icon> <text>
- Risk: <icon> <text>
- Effort: <icon> <text>
- Children: <count>
- Audit: <icon> <text>

## Producer Actions

None needed

## Notes

<freeform agent commentary>

## Conclusion

✅ Ready to ship
This completes the <skill_name> process for <id> (<title>).
```

### Layout rules

- **Header**: `# Completed <skill_name>` when the session verdict is ready
  (`# Completed plan`), `# Incomplete <skill_name>` otherwise (`# Incomplete
  audit`). Header and Conclusion derive from the same status and can never
  disagree.
- **Title line**: `**<title>** (<id>)` — work-item title bolded, id in parens.
- **Use Cases**: optional bulleted `- <text>` list of the work item's use
  cases, between the title line and the headline; omitted entirely (no
  heading) when none are supplied.
- **Headline**: 1-3 sentences of prose summarising the session.
- **User Facing Changes** (optional, `--user-facing-changes`): what the end
  user will see (and why) after the work, between the headline and the AC
  table; omitted when the argument is not supplied **and** the work item has
  no level-2 `## Impact` description section (the automatic fallback). It is
  **advisory** — it never changes the session AC table, the pane status or the
  Conclusion.
- **AC table**: rows are `| <ac#> | <Description> | <Metric> | <met|unmet> |`;
  the verdict column is literally `met` or `unmet`; AC numbers run 1..N in
  the order given. With no criteria, a single
  `| — | No acceptance criteria supplied | — | — |` row is rendered.
- **Work-Item Acceptance Criteria** (optional, `--ac-table`): the work item's
  AC **table rows** as `| <ac#> | <Description> | <Status> |`, status carried
  **verbatim** (`met`/`unmet`/`partial`/`modified`); a row with no status (the
  prose fallback of an un-migrated store) renders `—`, never guessed.
  `modified` rows also list the preserved wording and justification under
  `### Modified criteria (advisory)`. **Status is advisory** — the section
  never changes the session AC table, the pane status or the Conclusion — and
  it is omitted entirely when no rows are supplied, so an un-migrated caller's
  report stays byte-identical. It sits after the session AC table and before
  `## Meta-Data`.
- **Meta-Data**: one bullet per field as `<icon> <text>`; `Children` is a plain
  count. Deterministic from `wl show <id> --children --json` (see
  [Meta-Data](#meta-data)).
- **Producer Actions**: only actions the producer must take to **complete the
  current stage** — blocking only (see [Producer Actions](#producer-actions)).
  Default `None needed`; omit the flag when nothing is required.
- **Notes**: freeform context, caveats, assumptions; **must sit between
  `## Producer Actions` and `## Conclusion`**.
- **Conclusion**: the readiness verdict is the **first line** of the section,
  colour-coded (best-effort — colour is emitted only into a colour-capable
  sink, so pipes, files, redirected output and `TERM=dumb` receive the plain
  verdict with **no** escape bytes):
  - `✅ Ready to ship` (green) when every AC is `met`, followed by
    `This completes the <skill_name> process for <id> (<title>).`;
  - `🚫 Not ready to ship` (red) otherwise, followed by
    `<Skill_name> session for <id> (<title>) is incomplete.`
  The `next_action` value is no longer rendered; it is retained only for
  backward compatibility.
- **Terminator**: the rendered report's final line is `</end_session>` on its
  own line (terminal sessions only; question-ended sessions omit the report
  and the marker).

**Colour** (`colour_enabled()`), highest precedence first: explicit argument
(`colour=…` / `--colour` / `--no-colour`) > `NO_Colour` (never colour; not overridden
by `FORCE_Colour`) > `FORCE_Colour` (`1`/`true`/`yes`/`on`; colour even into a
non-terminal) > `TERM=dumb` > `sys.stdout.isatty()`. The default (`None`)
auto-detects, keeping agent-pasted reports escape-free. Detail:
[reference](../../docs/dev/report-skill-reference.md#colour-capability).

#### Audit verdict gate

**`✅ Ready to ship` implies the audit passed.** When the **audit** skill
renders the report (`--skill-name audit`, case-insensitive) the verdict is
gated on the resolved audit verdict in addition to the session ACs:

- audit `readyToClose: true` (legacy `Ready to close: Yes`) **and** every
  session AC `met` ⇒ `✅ Ready to ship`;
- audit `readyToClose: false` (legacy `Ready to close: No`) ⇒
  `🚫 Not ready to ship`, followed by
  ``Audit verdict: Ready to close: No — see `wl audit-show <id> --json`.``;
- no persisted audit at all ⇒ `🚫 Not ready to ship` (fail closed), followed
  by ``Audit verdict: not run — no persisted audit for <id>.``

The verdict is resolved from data the renderer already fetches (`auditResult`
or the legacy `audit` mirror) — no extra `wl` calls. Every other skill is
unchanged: it never consults the audit verdict. Full detail:
[reference](../../docs/dev/report-skill-reference.md#audit-verdict-gate).

### Producer Actions

`## Producer Actions` contains **only** actions the producer must take to
complete the **current** stage. It answers one question — *is the producer
blocking this work item right now?*

**Belongs**: answering an open question the stage is waiting on; making a
decision between named options; granting an approval/review the stage is gated
on; supplying missing access, credentials or a token; performing a manual step
the agent cannot (e.g. a UI-only configuration).

**Does NOT belong** — routine workflow progression, because the Conclusion's
ready/not-ready line already conveys the outcome and repeating progression
falsely signals a block: "Proceed to /skill:plan", "Run /skill:audit next",
"Proceed to the next stage", "Review the intake brief, then run /skill:plan",
"Next step: implement". When the only "action" is to continue the normal
workflow, the section reads exactly `None needed` (omit `--producer-actions`).
Reviewing a brief or report is part of the normal workflow — request only a
*decision*, an *approval* or a missing *input*.

The rule is enforced twice by design: this prose, and the renderer's
`normalise_producer_actions` guard (shared classifier
`shared/herdr_pane.py`; static gate
`scripts/check_producer_actions.py`). Classification is conservative —
ambiguous text renders unchanged, because hiding a real producer action is
worse than repeating a routine one. Positive/negative examples:
[reference](../../docs/dev/report-skill-reference.md#producer-actions-examples).

## Meta-Data

Rendered deterministically from `wl show <id> --children --json` — never from
the agent's memory. One bullet per field (`Type`, `Priority`, `Status`,
`Stage`, `Risk`, `Effort`, `Children`, `Audit`) as `<icon> <text>`;
`Children` is a plain count. Unknown/missing values render `— N/A`, known
values with no ContextHub icon render as plain text, and icons are decorative
(the textual value always accompanies them).

The audit field resolves `auditResult.readyToClose` first, then the legacy
`workItem.auditResult` / `workItem.audit` mirrors, else `❔ not run` — an
unaudited item never fabricates a verdict. Field sources, the full precedence
and the ContextHub icon/fallback set (**do not invent new icons**):
[reference](../../docs/dev/report-skill-reference.md#meta-data-sources).

## How to invoke the helper (the contract)

Other skills end with a compact final-step section carrying only their own
`--skill-name` and skill-session `--ac` lines. The full flag contract, caller
rules and path-resolution note live once in
[`../shared/skill-boilerplate.md`](../shared/skill-boilerplate.md#standardized-end-of-session-report);
this helper documents only what is renderer-specific: `--use-case "<string>"`
supplies the work item's use-case text, `--user-facing-changes "<text>"`
supplies the advisory `## User Facing Changes` section (omitted → fallback to
the work item's `## Impact` description section; omitted there too → no
section), and `--ac-table` renders the work item's acceptance-criteria table
rows in a separate advisory section with their status, so a `met`/`modified`
criterion is visible verbatim without touching the session verdict.

### Final step: standardized end-of-session report

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> \
  --skill-name <skill-name> \
  --headline "<1-3 sentence headline summary>" \
  --ac "<skill-session deliverable>|<verification metric>|met" \
  [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>] \
  [--use-case "<use-case string>"] [--user-facing-changes "<text>"] [--ac-table]
```

> **Note:** `--ac` records the skill session's own deliverables, not the work
> item's feature ACs (shown in Use Cases); paste it verbatim into your final
> response, then close with `<work-item-id>: <one-line summary>`, followed by
> `</end_session>` on its own line as the very last line — nothing after it. The
> rendered report ends with `</end_session>` for terminal sessions;
> question-ended sessions do not render the marker.

## Pane-title status indicator

The CLI also prepends a status prefix to the current herdr pane label, so an
operator watching a grid of panes sees at a glance how each session ended
without opening the pane. The prefix is prepended to the existing title (e.g.
`✅ Manually triggered intake`) and the update is idempotent — re-running
replaces the prefix rather than stacking a second one.

| Status | When | Icon | Text fallback |
|--------|------|------|---------------|
| `done` | All ACs `met` and no substantive producer content | ✅ | `Done` |
| `note` | All ACs `met` but substantive Producer Actions / Notes | ⚠️ | `Note` |
| `attention` | Any AC verdict other than `met` (`unmet`/`partial`/`adjusted`), or an abort/failure | 🚫 | `Attention` |

- **Derivation** is from the supplied AC verdicts, Producer Actions and Notes
  (`adjust`/`partial` count as not fully met → red). Producer actions go
  through the shared routine-next-step classifier (`shared/herdr_pane.py`), so
  "Proceed to /skill:plan" yields `done`, never `note` — the same classifier
  the renderer uses to normalise the section, so the two cannot disagree.
- **Text fallbacks** reuse `--no-icons` / `WL_NO_ICONS=1` (no colour coding).
- **Length**: the combined title is bounded to herdr's 60-character limit,
  preserving a trailing ` - <work-item-id>` suffix when truncation is needed.
- **Abort paths** (`intake.py abort`, `implement.py abort`, audit-runner
  non-zero exits) set the red state directly, even when no report is rendered.
- **Fail-open**: outside a herdr pane (no `HERDR_PANE_ID`), when the `herdr`
  CLI is unavailable, or if the rename call fails, the update is skipped
  silently and never breaks the skill run.

Full derivation detail:
[reference](../../docs/dev/report-skill-reference.md#pane-title-status-indicator).

## Renderer

`$(skill_path report)/scripts/render_report.py` is the caller-facing entry
point (CLI: `render_report.py <id> --skill-name ... --ac ... [--use-case]
[--ac-table] [--colour|--no-colour] [--json] [--no-icons]`). It fetches the
item via `wl show <id> --children --json` — the worklog store is resolved
through the shared prefix-to-sibling scan, so it works from any cwd including
worktrees — and prints the report.

The public functions (`render_report`, `render_report_from_workitem`,
`render_from_wl`, `render_metadata`,
`normalise_work_item_acceptance_criteria`,
`render_work_item_acceptance_criteria`, `normalise_producer_actions`,
`colour_enabled`) keep their signatures and contracts in the
[reference](../../docs/dev/report-skill-reference.md#renderer), together with
[worked example reports](../../docs/dev/report-skill-reference.md#example-rendered-reports).

Tests: `./tests/test_render_report.py`, `./tests/test_render_report_ac_table.py`
and `./tests/test_render_report_user_facing_changes.py` (offline — fixture
JSON and the shared `shared.tests.ac_table_fixtures`, no live `wl` calls). Agent test execution
must go through the test skill (`/skill:test`).

## Related

- `../audit/SKILL.md` — audit's **persisted, machine-verified** report format
  is preserved; only its end-of-session summary reconciles with this template.
- **ContextHub** (sibling project, `docs/icons-design.md` / `src/icons.ts`) —
  canonical icon set consumed by the `wl` CLI.
- `../effort-and-risk/SKILL.md` — risk and effort t-shirt values in Meta-Data.
- `../shared/status_lifecycle.py` — the status/stage transitions reflected by
  the Meta-Data Status/Stage fields.
- `../shared/tool-output-budget.md` — size every read/search before rendering
  the report (`jq` over `cat`, ~10 KB per result).
