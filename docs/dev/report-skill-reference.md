# Report skill reference

Deep detail for the [report SKILL.md](../../skill/report/SKILL.md) — the helper
that renders the canonical end-of-session report every work-item skill
produces. The brief carries the operational rules (template, tables, verdict
gate, invocation); this page holds the long-form rationale, the worked
examples, the full colour precedence, the pane-title derivation and the
renderer API.

Relocated from `skill/report/SKILL.md` by SA-0MWY53WBL006J5XJ (child of
SA-0MWXB2WIY007JGC5, "Review all SKILL.md files"); the size accounting and
no-regression evidence live in
[report-skill-size-reduction-report.md](report-skill-size-reduction-report.md).

## Layout rules — full detail

The exact section order is normative: do not reorder, do not rename.

- **Header**: `# Completed <skill_name>` (the calling skill's name, e.g.
  `# Completed plan`) when the session verdict is ready, `# Incomplete
  <skill_name>` otherwise. The header and the Conclusion derive from the same
  status value, so they can never disagree.
- **Title line**: `**<title>** (<id>)` — the work-item title bolded, id in
  parens.
- **Use Cases**: optional bulleted list of the work item's use cases,
  inserted between the title line and the headline. Omitted entirely (no
  heading) when no use cases are supplied. Each item is a `- <text>` line.
- **Headline**: 1-3 sentences of prose summarising the session.
- **User Facing Changes** (optional): what the end user will see (and why)
  after the work, inserted between the headline and the AC table. Supplied
  via `--user-facing-changes`; when the argument is omitted the renderer
  falls back to the work item's level-2 `## Impact` section from its
  description (only an exact level-2 heading matches — `### Impact` and
  similar headings are ignored). Omitted entirely (no heading) when neither
  source exists. **Advisory**: it never changes the session AC table, the
  pane status or the Conclusion.
- **AC table**: rows are `| <ac#> | <Description> | <Metric> | <met|unmet> |`
  with the verdict column literally `met` or `unmet`. AC numbers run
  1..N in the order given. When no criteria were evaluated, a single
  `| — | No acceptance criteria supplied | — | — |` row is rendered.
- **Work-Item Acceptance Criteria** (optional): rendered only when the caller
  supplies the worklog acceptance-criteria **table rows**
  (`--ac-table` / `work_item_acceptance_criteria`). Rows are
  `| <ac#> | <Description> | <Status> |` with the table status carried
  **verbatim** (`met`/`unmet`/`partial`/`modified`); a row with no status (the
  description-prose fallback of an un-migrated store) renders `—` and is never
  guessed from the criterion text. `modified` rows additionally list the
  preserved original wording and the justification under
  `### Modified criteria (advisory)`. **Status is advisory**: this section
  never changes the session AC table, the pane status or the Conclusion.
  Omitted entirely (no heading) when no rows are supplied, so an un-migrated
  caller's report is byte-identical to before. It sits after the session AC
  table and before `## Meta-Data`.
- **Meta-Data**: each field on its own bullet as `<icon> <text>`; `Children`
  is a plain count (no ContextHub icon exists for it). Deterministic from
  `wl show <id> --children --json` (see [Meta-Data](#meta-data-sources)).
- **Producer Actions**: actions the producer must take to **complete the
  current stage** — blocking only. Default `None needed`; omit the flag
  entirely when nothing is required. Routine workflow progression is **not**
  a producer action (see [Producer Actions](#producer-actions-examples)).
- **Notes**: freeform — context, caveats, assumptions that do not fit the
  structured sections. **Must sit between `## Producer Actions` and
  `## Conclusion`**.
- **Conclusion**: the readiness verdict is the **first line** of the section,
  on its own line, colour-coded via ANSI escapes (best-effort — colour is
  emitted only into a colour-capable sink, so pipes, files, redirected output
  and `TERM=dumb` receive the plain verdict with **no** escape bytes):
  - `✅ Ready to ship` in green (`\033[32m…\033[0m`) when every AC is `met`,
    followed by `This completes the <skill_name> process for <id> (<title>).`;
  - `🚫 Not ready to ship` in red (`\033[31m…\033[0m`) otherwise, followed by
    `<Skill_name> session for <id> (<title>) is incomplete.`

  The `next_action` value is no longer rendered; it is retained only for
  backward compatibility.
- **Terminator**: the rendered report's final line is `</end_session>` on its
  own line (only for terminal sessions; question-ended sessions omit the
  report and the marker).

## Colour capability

`colour_enabled()` decides whether escapes are emitted, in this precedence:

1. An explicit argument — `render_report(..., colour=True|False)` / CLI
   `--colour` / `--no-colour` — is the most specific instruction and always
   wins (a deliberate per-invocation override).
2. `NO_Colour` (any non-empty value — <https://no-colour.org>) — never colour;
   an env-level opt-out is not overridden by `FORCE_Colour`.
3. `FORCE_Colour` (`1`/`true`/`yes`/`on`) — colour even when stdout is not a
   terminal (tests, CI, log viewers that render ANSI).
4. `TERM=dumb` — never colour.
5. `sys.stdout.isatty()` — colour only for a terminal.

The default (`None`) is auto-detection (steps 2-5), which is what keeps
agent-pasted reports escape-free.

## Audit verdict gate

**`✅ Ready to ship` in the Conclusion implies the audit passed.** When the
report is rendered by the **audit** skill (`--skill-name audit`,
case-insensitive), the verdict is gated on the resolved audit verdict in
addition to the session ACs:

- audit `readyToClose: true` (legacy `Ready to close: Yes`) **and** every
  session AC `met` ⇒ `✅ Ready to ship`;
- audit `readyToClose: false` (legacy `Ready to close: No`) ⇒
  `🚫 Not ready to ship`, followed by
  ``Audit verdict: Ready to close: No — see `wl audit-show <id> --json`.``;
- no persisted audit at all ⇒ `🚫 Not ready to ship` (fail closed), followed by
  ``Audit verdict: not run — no persisted audit for <id>.``

The header (`# Completed audit` / `# Incomplete audit`) derives from the same
gated status, so the header and the Conclusion can never disagree. The verdict
is resolved from data the renderer already fetches (`auditResult` or the legacy
`audit` mirror) — no extra `wl` calls. Every other skill is unchanged: it never
consults the audit verdict.

## Meta-Data sources

The renderer reads every Meta-Data field from
`wl show <id> --children --json` — never from the agent's memory:

| Field | Source (`wl show --children --json`) | Icon source |
|-------|--------------------------------------|-------------|
| Type | `workItem.issueType` | epic only (ContextHub epic icon) |
| Priority | `workItem.priority` | ContextHub priority set |
| Status | `workItem.status` | ContextHub status set |
| Stage | `workItem.stage` | ContextHub stage set |
| Risk | `workItem.risk` | ContextHub risk set |
| Effort | `workItem.effort` | ContextHub effort set (incl. full-text aliases) |
| Children | `children` array length | — (count only) |
| Audit | `auditResult` (`null` → not run; `readyToClose` true/false) | ContextHub audit set |

The audit verdict is resolved deterministically, in this precedence order:

1. the structured top-level `auditResult.readyToClose` (authoritative);
2. a legacy boolean `workItem.auditResult` (keeps simple-dict callers working);
3. the legacy `workItem.audit` mirror — an explicit
   `Ready to close: Yes|No` line in `audit.text` wins, otherwise a `status`
   of `Complete` (or similar) is treated as a pass;
4. otherwise `unknown` → `❔ not run` (an unaudited item never fabricates a
   verdict).

Unknown/missing values render the neutral marker `— N/A`; known values with
no ContextHub icon (e.g. non-epic issue types) render as plain text. Icons
are decorative — the textual value always accompanies them.

### Icon mappings (ContextHub canonical set)

Source of truth: the **ContextHub** project (sibling of this repo —
``docs/icons-design.md`` spec and ``src/icons.ts`` implementation, consumed by
the `wl` CLI). The report helper mirrors these mappings — do not invent new
icons in individual skills. Bracketed-text fallbacks are used when icons are
unavailable (`--no-icons` / `WL_NO_ICONS=1` / non-emoji terminals); the
fallback always accompanies the icon so reports stay readable everywhere.

| Field | Value | Icon | Fallback |
|-------|-------|------|----------|
| Priority | critical | 🚨 | `[CRIT]` |
| Priority | high | ⭐ | `[HIGH]` |
| Priority | medium | 📋 | `[MED]` |
| Priority | low | 🐢 | `[LOW]` |
| Status | open | 🔓 | `[OPEN]` |
| Status | in-progress | 🔄 | `[INPR]` |
| Status | completed | ✔️ | `[DONE]` |
| Status | blocked | ⛔ | `[BLKD]` |
| Status | deleted | 🗑️ | `[DEL]` |
| Status | input_needed | 💬 | `[HELP]` |
| Stage | idea | 💡 | `[IDEA]` |
| Stage | intake_complete | 📥 | `[INTAKE]` |
| Stage | plan_complete | 📋 | `[PLAN]` |
| Stage | in_progress | 🛠️ | `[PROG]` |
| Stage | in_review | 🔍 | `[REVIEW]` |
| Stage | done | 🏁 | `[DONE]` |
| Risk | low | 🌱 | `[LOW]` |
| Risk | medium | ⚠️ | `[MED]` |
| Risk | high | 🔥 | `[HIGH]` |
| Risk | severe | 🚨 | `[SEV]` |
| Effort | XS / extra small | 🐜 | `[XS]` |
| Effort | S / small | 🐇 | `[S]` |
| Effort | M / medium | 🐕 | `[M]` |
| Effort | L / large | 🐘 | `[L]` |
| Effort | XL / extra large / xlarge | 🐋 | `[XL]` |
| Audit | passed (`readyToClose: true`) | ✅ | `[YES]` |
| Audit | failed (`readyToClose: false`) | ❌ | `[NO]` |
| Audit | not run (`auditResult: null`) | ❔ | `[UNKN]` |
| Type | epic | 🏰 | `[EPIC]` |

> **Note:** `src/icons.ts` pads some CLI fallbacks for column alignment
> (e.g. `[MED ]`, `[LOW ]`, `[DEL ]`); the report helper uses the unpadded
> documented values so bracketed text stays clean in markdown.

## Producer Actions examples

The normative rule: `## Producer Actions` contains **only** actions the
producer must take to complete the **current** stage. It answers one
question — *is the producer blocking this work item right now?*

**Belongs in Producer Actions** (blocking, current-stage, agent cannot do it):

- answering an open question the stage is waiting on;
- making a decision between named options;
- granting an approval/review the stage is gated on;
- supplying missing access, credentials, or a token;
- performing a manual step the agent cannot (e.g. a UI-only configuration).

**Does NOT belong** — routine workflow progression. The Conclusion's
standalone ready/not-ready verdict line already conveys the outcome, so
repeating progression here falsely signals that the producer is blocking:

- "Proceed to /skill:plan", "Run /skill:audit next";
- "Proceed to the next stage" / "Proceed with implementation";
- "Review the intake brief, then run /skill:plan";
- "Next step: implement".

When the only "action" is to continue the normal workflow, the section must
read exactly `None needed` (omit `--producer-actions` entirely). Reviewing a
brief or report is part of the normal workflow — only request a *decision*
("choose A or B"), an approval, or a missing *input*.

Positive / negative examples of the rendered section:

```markdown
## Producer Actions

None needed
```

```markdown
## Producer Actions

Answer the OPEN QUESTION in the blocking comment before `/skill:plan` can start.
```

```markdown
## Producer Actions

Proceed to /skill:plan        <!-- WRONG: progression is not a producer action -->
```

The rule is enforced twice, by design: this prose is the primary fix, and the
renderer's `normalise_producer_actions` guard (backed by the shared classifier
`shared/herdr_pane.py`) keeps a report correct when an agent ignores it.
`skill/report/scripts/check_producer_actions.py` is the static gate that scans
every skill's final-step template for the same anti-pattern. Classification is
conservative — ambiguous text is rendered unchanged, because hiding a real
producer action is worse than repeating a routine one.

## Pane-title status indicator

When the report is rendered through the CLI, the helper also prepends a
status prefix to the current herdr pane label (the pane title), so an operator
watching a grid of panes can see at a glance how each session ended — without
opening the pane.

The prefix is prepended to the existing title (e.g. `✅ Manually triggered
intake`) and the update is idempotent: re-running replaces the prefix rather
than stacking a second one.

| Status | When | Icon | Text fallback |
|--------|------|------|---------------|
| `done` | All ACs `met` and no substantive producer content | ✅ | `Done` |
| `note` | All ACs `met` but substantive Producer Actions / Notes | ⚠️ | `Note` |
| `attention` | Any AC verdict other than `met` (`unmet`/`partial`/`adjusted`), or an abort/failure | 🚫 | `Attention` |

- **Derivation** is from the supplied AC verdicts, Producer Actions and Notes
  (`adjust`/`partial` count as not fully met → red). Producer actions are
  routed through the shared routine-next-step classifier
  (`shared/herdr_pane.py`), so a routine next step ("Proceed to
  /skill:plan") yields `done`, never `note` — the same classifier the
  renderer uses to normalise the section, so the two can never disagree.
- **Text fallbacks** reuse the renderer's `--no-icons` / `WL_NO_ICONS=1`
  mechanism (no colour coding).
- **Length**: the combined title is bounded to herdr's 60-character limit,
  preserving a trailing ` - <work-item-id>` suffix when truncation is needed.
- **Abort paths** (`intake.py abort`, `implement.py abort`, audit-runner
  non-zero exits) set the red state directly, even when no report is rendered.
- **Fail-open**: outside a herdr pane (no `HERDR_PANE_ID`), when the `herdr`
  CLI is unavailable, or if the rename call fails, the update is skipped
  silently and never breaks the skill run.

## Renderer

`$(skill_path report)/scripts/render_report.py`:

- `render_report(...)` → full report markdown. Accepts an optional
  ``use_cases`` parameter (list of strings or ``None``); when provided,
  a ``## Use Cases`` section is rendered between the title line and the
  headline. Accepts an optional ``user_facing_changes`` parameter; when
  provided (non-blank), a ``## User Facing Changes`` section is rendered
  between the headline and the AC table — omitted when ``None`` or blank.
  The optional ``audit_verdict`` parameter
  (``"yes"``/``"no"``/``"unknown"``) gates the Conclusion for the **audit**
  skill (fails closed when omitted — see
  [Audit verdict gate](#audit-verdict-gate)). The optional
  ``work_item_acceptance_criteria`` parameter takes worklog AC **table rows**
  (``id``, ``text``, ``status``, ``original_text``, ``justification``;
  camelCase CLI rows and legacy 4-tuples also accepted) and renders the
  advisory `## Work-Item Acceptance Criteria` section.
- `normalise_work_item_acceptance_criteria(rows)` → the advisory rows
  (``ac``, ``text``, ``status``, ``original_text``, ``justification``);
  `render_work_item_acceptance_criteria(rows)` → the rendered section lines
  (``[]`` when no rows).
- `render_metadata(work_item, children=None, audit_result=None)` → the `## Meta-Data` bullet block. `audit_result` is the **top-level** `auditResult` object from the `wl show --json` envelope; when omitted, the legacy `workItem.auditResult` / `workItem.audit` fallbacks apply (see [Meta-Data sources](#meta-data-sources)).
- `render_report_from_workitem(work_item, *, skill_name, headline, acceptance_criteria, ..., children=None, audit_result=None, use_cases=None, colour=None, user_facing_changes=None)` → full report from an already-fetched work-item dict plus the envelope's structured `auditResult`. It resolves the audit verdict and forwards it to `render_report`, so an audit report's Conclusion always agrees with its Meta-Data `Audit:` line. When `user_facing_changes` is omitted (`None`) it falls back to `extract_impact_section(work_item["description"])` — the work item's level-2 `## Impact` section body — and forwards that; when neither exists the section is omitted.
- `extract_impact_section(description)` → the body of the level-2 `## Impact` section in a description (to the next heading of any level), or `""` when missing/empty/non-string. `### Impact` and headings such as `## Impactful changes` never match, and the read is fail-open.
- `normalise_producer_actions(producer_actions)` → collapses routine-only
  producer actions to `None needed` (returning genuine blocking text
  verbatim) and writes **one** stderr diagnostic naming the discarded text.
  It delegates to the single shared classifier
  `shared/herdr_pane.py:normalise_producer_actions`, which the pane
  status derivation consumes too, so both paths agree by construction.
- `render_from_wl(skill_name, work_item_id, ..., use_cases=None, colour=None, include_ac_table=False, user_facing_changes=None)` → fetches the `wl show <id> --children --json` envelope and threads its top-level `auditResult` into the metadata. With `include_ac_table=True` it also reads the item's AC table rows through the shared reader (`shared.tree_coverage.fetch_acceptance_criteria`, prose fallback included) for the advisory section; the read is fail-open (a reader failure omits the section with one stderr diagnostic and never breaks the report). `user_facing_changes` is forwarded; when omitted the fetched work item's `## Impact` description section is used as the fallback.
- `colour_enabled(env=None, stream=None)` → whether ANSI colour may be
  emitted into `stream` (see [Colour capability](#colour-capability)).
- CLI (`render_report.py <id> --skill-name ... --ac ... --use-case ... [--user-facing-changes "<text>"] [--ac-table] [--colour|--no-colour]`): fetches the item
  via `wl show <id> --children --json` (worklog store resolved via the
  shared prefix-to-sibling scan, so it works from any cwd incl. git
  worktrees) and prints the report. Use `--use-case` (repeatable) to
  supply use-case strings; `--user-facing-changes` supplies the advisory
  `## User Facing Changes` text (omit it to fall back to the work item's
  `## Impact` description section; neither present omits the section);
  `--ac-table` adds the advisory work-item AC section from the AC table
  (prose fallback for an un-migrated store); `--colour` forces escapes into
  a non-terminal sink and `--no-colour` guarantees plain text (default:
  auto-detect). The `--json` stdin path accepts `--user-facing-changes`
  too and performs the same `## Impact` fallback.

Tests: `./tests/test_render_report.py`,
`./tests/test_render_report_ac_table.py` and
`./tests/test_render_report_user_facing_changes.py` (offline — fixture JSON
and the shared `shared.tests.ac_table_fixtures`, no live `wl` calls). Agent test
execution must go through the
test skill (`/skill:test`) — the Test execution policy in
AGENTS_GLOBAL.md prohibits direct `pytest` invocations.

## Example rendered reports

```markdown
# Completed plan

**Standardize skill session end-of-session reporting via helper report skill** (<work-item-id>)

## Use Cases

- As a producer reviewing a report, I want to see the work item's objectives
  at a glance alongside the skill's outcome.
- As an agent producing a report, I want a clear, documented way to pass use
  cases into the report renderer so I can include them in my output.

Planned the 4-feature breakdown and created 4 child items in test-first order.

## Acceptance Criteria

| AC# | Description | Metric | Verdict |
|---|---|---|---|
| 1 | Plan approved by operator | Interactive approval | met |
| 2 | Child items created in dependency order | wl show --children | met |

## Meta-Data

- Type: feature
- Priority: 📋 medium
- Status: 🔄 in-progress
- Stage: 📋 plan_complete
- Risk: ⚠️ Medium
- Effort: 🐕 Medium
- Children: 4
- Audit: ❔ not run

## Producer Actions

None needed

## Notes

Plan deferred until the report-helper tests land (dependency: tests → impl → wiring → docs).

## Conclusion

✅ Ready to ship
This completes the plan process for <work-item-id> (Standardize skill session end-of-session reporting via helper report skill).
```

### Non-plan example: audit

The audit skill's AC table records **audit session** deliverables (audit was
performed, verdict determined), not the work item's feature ACs — which are
displayed in the Use Cases section instead.

```markdown
# Completed audit

**Add unit tests for the payment processing module** (<work-item-id>)

## Use Cases

- As a developer, I want my payment module to be tested for edge cases.
- As a reviewer, I want confidence that the ACs are fully covered.

Performed a comprehensive audit of the work item's implementation against
its acceptance criteria.

## Acceptance Criteria

| AC# | Description | Metric | Verdict |
|---|---|---|---|
| 1 | Audit performed — work item assessed against ACs | audit report generated | met |
| 2 | Audit verdict determined and recorded | verdict stated | met |

## Meta-Data

- Type: feature
- Priority: ⭐ high
- Status: 🔄 in-progress
- Stage: 🔍 in_review
- Risk: ⚠️ Medium
- Effort: 🐇 Small
- Children: 2
- Audit: ✅ passed

## Producer Actions

None needed

## Notes

All feature ACs are covered by tests; implementation follows the design docs.

## Conclusion

✅ Ready to ship
This completes the audit process for <work-item-id> (Add unit tests for the payment processing module).
```
