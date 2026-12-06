# Report SKILL.md size-reduction report

Work item: SA-0MWY53WBL006J5XJ (child of SA-0MWXB2WIY007JGC5, "Review all
SKILL.md files").

This report records the 2026-12 reduction of `skill/report/SKILL.md` from a
22.8 KB helper brief to a 13.8 KB agent-facing brief, with the deep detail
relocated to `docs/dev/report-skill-reference.md`, and the evidence that no
functional instruction was lost.

## Result

| Metric | Before | After | Change |
|---|---|---|---|
| Size | 22,832 bytes | 13,842 bytes | −39.4 % |
| Lines | 510 | 288 | −43.5 % |
| Target | — | `< 14 KB` (14,336 bytes) | met with ~500 bytes margin |
| Work-item / comment ID references | 1 comment id in a Producer Actions example | 0 | removed |
| Backticked CLI flags documented | 13 | 13 | none lost |
| Icon-table rows | 30 | 30 (reference, verbatim) | none lost |
| AC-number traceability markers | 2 (`Colour capability (AC3)`, `(AC5)`) | 0 | removed |

The relocation corpus is `skill/report/SKILL.md` (13,842 bytes) plus
`docs/dev/report-skill-reference.md` (19,804 bytes): the deep detail is
preserved, but only the operational brief is loaded in an agent session.

## Where the detail went

`docs/dev/report-skill-reference.md` is the new canonical home for the
relocated detail. The brief keeps the operational rules and links to the
reference section that carries the full prose:

| Old section | Old size | Treatment |
|---|---|---|
| Purpose, When to use | 942 B | Condensed; helper-vs-caller boundary and the paste-verbatim rule kept. |
| The canonical report template | 793 B | Kept **verbatim** — it is the deliverable. |
| Layout rules | 3,081 B | Condensed to the normative bullets (header, title, use cases, headline, AC table, advisory AC table, Meta-Data, Producer Actions, Notes, Conclusion, terminator); the long-form rationale moved to [Layout rules — full detail](report-skill-reference.md#layout-rules--full-detail). |
| Colour capability (`AC3`) | 779 B | Precedence compressed into one paragraph in the brief; the numbered precedence and `NO_COLOR`/`FORCE_COLOR` rationale live in the reference. |
| Audit verdict gate | 1,239 B | Kept as three bullets plus the no-extra-`wl`-calls rule; the header/Conclusion agreement rationale is in the reference. |
| Producer Actions | 1,945 B | Normative rule, belongs/does-not-belong lists and the `None needed` rule kept; the three rendered examples and the enforcement rationale moved to the reference. |
| Meta-Data | 1,501 B | Source table and audit-precedence ordered list moved to the reference; the brief keeps the determinism rule and the resolution summary. |
| Icon mappings | 1,991 B | Table (30 rows) moved verbatim to the reference; the brief keeps "do not invent new icons" and the fallback contract. |
| How to invoke / Final step | 1,534 B | Kept — the shared contract pointer and the renderer-specific flags (`--use-case`, `--ac-table`) are operational. |
| Pane-title status indicator | 1,864 B | Status table and the five behaviour bullets kept; the full derivation narrative moved to the reference. |
| Renderer | 3,766 B | Reduced to the CLI contract and the public-function inventory; the per-function signatures and behaviour moved to the reference. |
| Example rendered report (plan + audit) | 2,513 B | Both examples moved verbatim to the reference; the brief links them. |
| Related | 684 B | Kept, with the effort/status links condensed. |

## Evidence that no functional instruction was lost

1. **Template unchanged.** The canonical report template block is byte-for-byte
   the same as the pre-reduction version — section order, headings, AC row
   shape and the `</end_session>` convention are untouched.
2. **CLI flag inventory.** Every backticked flag token in the old brief (13:
   `--ac`, `--ac-table`, `--children`, `--colour`, `--headline`, `--json`,
   `--next-action`, `--no-colour`, `--no-icons`, `--notes`,
   `--producer-actions`, `--skill-name`, `--use-case`) still appears in the new
   brief; a scripted set difference is empty.
3. **Relocation, not deletion.** Every trimmed paragraph is carried in full by
   `docs/dev/report-skill-reference.md`, and each brief section links to the
   matching reference anchor (`#colour-capability`, `#audit-verdict-gate`,
   `#producer-actions-examples`, `#meta-data-sources`,
   `#pane-title-status-indicator`, `#renderer`,
   `#example-rendered-reports`).
4. **Icon table preserved verbatim.** All 30 ContextHub icon/fallback rows from
   the old brief appear unchanged in the reference (row-by-row comparison, no
   differences).
5. **Caller contracts intact.** The brief still names
   `../shared/skill-boilerplate.md` (required by
   `tests/test_skill_boilerplate_docs.py`), still contains the
   `## Final step: standardized end-of-session report` heading and the
   `python3 $(skill_path report)/scripts/render_report.py <work-item-id>`
   invocation (required by `tests/test_report_wiring_hygiene.py` and scanned by
   `scripts/check_producer_actions.py`), and still instructs the agent to
   "paste it verbatim into" its final response.
6. **Relative links resolve.** Every relative markdown link in the new brief
   resolves to an existing file (checked by
   `tests/test_skill_link_hygiene.py`).
7. **Renderer behaviour untouched.** Only documentation changed — no script
   under `skill/report/scripts/` was modified.

## Verification

- `skill/skill-linter/scripts/lint_skills.py --target skill/report/SKILL.md
  --json` → 0 findings (no duplicates, no non-essential IDs, no workflow
  comments).
- `skill/report/scripts/check_producer_actions.py --json` → `success: true`,
  `templates_scanned: 17`, `match_count: 0`.
- Changed-scope run (`run_tests.py --scope changed --json`): success, 0
  failures.
- Full suite (`run_tests.py --scope full --json`, the audit-accepted cache
  entry for this tree): success, 0 failures, suite exit code 0. The first full
  run caught one wording regression — the "paste it verbatim into" visibility
  phrase had wrapped across lines, which `tests/test_report_wiring_hygiene.py`
  asserts contiguously; the phrase was reworded onto one line and the full
  suite re-ran green.

## Documentation updated alongside

- `README.md` — the report-skill entry links the new reference.
- `skill/shared/skill-boilerplate.md` — the renderer-detail pointer now names
  the deep reference as well as the helper brief.
