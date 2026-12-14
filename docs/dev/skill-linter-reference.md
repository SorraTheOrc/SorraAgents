# Skill-linter reference

Canonical contract for the `skill-linter` skill
(`skill/skill-linter/scripts/lint_skills.py`): rules, report schema, exit
codes, `--apply` contract and cron helper, precise enough to re-implement and
re-test from this page. Work items: SA-0MWGAZMJX008CRLD (documentation
deliverable of parent SA-0MWFP1E9P0027EOE); context-size extension
SA-0MX2FKL9P002FXBL.

## 1. Purpose

The linter scans the repository's agent-instruction documents and reports:

1. **Duplicate content** — blocks repeated inside one document (`duplicate` /
   `near_duplicate`) or shared across documents (`documented_elsewhere`).
2. **Traceability noise** — non-essential work-item IDs and workflow-comment
   lines (session logging, dispatch, claim release, phase chatter).
3. **Context-size bloat** — repeated template sections, oversized code blocks,
   commented-out code, a frontmatter `description` restated in the body, and
   content the skill's `docs/dev/<name>-skill-reference.md` already holds.

Detection is **deterministic** (regex and structural comparison only; no LLM
call gates, changes or waives a finding). The linter is **read-only by
default**; a scheduled run is always a dry run. Every finding carries an
estimated `token_savings` from one fixed, dependency-free heuristic —
`chars / 4` (`CHARS_PER_TOKEN` = `4`), matching
`skill/context-audit/scripts/measure_context.py`.

## 2. Invocation and CLI surface

`python3 $(skill_path skill-linter)/scripts/lint_skills.py` is the entry point
(dry run by default); `$ --help` lists the flags.

| Flag | Default | Effect |
|---|---|---|
| `--root PATH` | `.` | Repository root the default scope and relative targets resolve against; echoed (resolved, absolute) as the report's `root`. |
| `--target PATH` | none | Scan one file or directory (repeatable). **Replaces** the default scope entirely — see §3. |
| `--apply` | off | Apply `FIX_SAFE` findings; recommendations are still only reported (§8). |
| `--dry-run` | **on** | Report what would change and modify nothing. Wins over `--apply`: `--apply --dry-run` is a dry run. |
| `--json` | off | Emit the JSON report (§6.2) instead of the text report (§6.1). |
| `--install-cron [SCHEDULE]` | `weekly` when omitted | Print a crontab line for a scheduled dry-run report; **prints only, never installs** (§9). |
| `--allow-id ID` | none (empty allow-list) | Work-item ID that is essential: preserved by detection and stripping. Repeatable. |
| `--min-lines N` | `MIN_DUPLICATE_LINES` = `3` | Minimum consecutive non-blank lines in a duplicate block; `N < 2` is a usage error. |
| `--min-chars N` | `MIN_DUPLICATE_CHARS` = `80` | Minimum characters in a duplicate block; negative values are usage errors. |
| `--max-code-lines N` | `DEFAULT_MAX_CODE_LINES` = `20` | Maximum content lines in a fenced code block before `oversized_code_block` flags it; `N < 1` is a usage error. |
| `--template-min-skills N` | `DEFAULT_TEMPLATE_MIN_SKILLS` = `3` | Minimum skills whose same-heading section must repeat near-identically before `template_section` flags it; `N < 2` is a usage error. |
| `--help` | — | Usage summary. |

## 3. Scan scope

**Default scope** (`DEFAULT_SKILL_GLOB` = `skill/*/SKILL.md`, plus
`DEFAULT_ROOT_DOCUMENTS` = `AGENTS.md` and `AGENTS_GLOBAL.md` at the repo
root): every `skill/<name>/SKILL.md` one level deep and the two root AGENTS
docs. Nothing else is scanned by default — not `skill/<name>/README.md`, nested
`AGENTS.md`, `command/` or `docs/`. Missing root documents are absent; hidden
directories are never traversed. `~/.pi/agent/skills` symlinks this repo's
`skill/`.

**`--target` override** replaces the default scope entirely:

- a **file** target is read as-is, even outside `--root`;
- a **directory** target expands recursively over `SCAN_DOCUMENT_NAMES` =
  `SKILL.md`, `AGENTS.md`, `AGENTS_GLOBAL.md` (hidden dirs skipped);
- repeated targets scan together and overlaps read each document once;
- relative targets join `--root`; missing targets and non-UTF-8 files are usage
  errors (exit `2`) with an actionable message.

Report paths are root-relative POSIX paths (absolute when the target lies
outside `--root`). Reference docs are never part of the scope: they are only
side-read for `reference_doc_creep` (§4.10).

## 4. Detection rules

Findings are ordered deterministically by first span: `(path, start_line,
kind)`. Re-running the same scan over the same tree produces byte-identical
reports. Cross-document shared blocks are reported as `documented_elsewhere`
(§4.5) and the covered `duplicate`/`near_duplicate` finding is suppressed, so
those two kinds describe within-document repetition. The text report re-orders
by estimated token saving (§6.1); the JSON `findings` array keeps this order.

### 4.1 Exact duplicate blocks (`duplicate`, `FIX_SAFE`)

Constants: `MIN_DUPLICATE_LINES` = `3`, `MIN_DUPLICATE_CHARS` = `80`.

Slide a `MIN_DUPLICATE_LINES`-line window over each document, skipping windows
containing a blank line (blank lines bound a block). Normalise each window to
its per-line `str.strip()` tuple (internal spacing and case are **not**
normalised); keep shared keys, extend runs to the longest common non-blank run,
and claim longest runs first so a claimed start or consumed range is skipped.
Report a run when ≥2 live occurrences remain and the first span's original text
is ≥ `MIN_DUPLICATE_CHARS` chars: one finding with `kind = "duplicate"`,
`fix_class = "safe"`, `text` = first occurrence, and one span per live
occurrence (root-relative path, 1-based `start_line`/`end_line`, original
lines). Reporting keeps original indentation.

Worked example: the same three lines at lines 5–7 and 12–14 of
`skill/alpha/SKILL.md` → one finding with spans `5–7` and `12–14`.

### 4.2 Near-duplicate blocks (`near_duplicate`, `FIX_RECOMMENDATION`)

Similar-but-not-identical blocks need judgement, so they are recommendations
and never auto-applied. The CLI always enables this detector
(`include_near=True`); the library default (`ScanConfig.include_near`) is
`False`. Candidate windows are blank-free `MIN_DUPLICATE_LINES`-line windows of
≥ `MIN_DUPLICATE_CHARS` chars, excluding lines covered by an exact duplicate.
Only pairs sharing ≥1 identical normalised line are compared (inverted line
index); identical windows and same-file starts < `MIN_DUPLICATE_LINES` apart
are skipped. `SequenceMatcher` ratio over raw window text ≥
`NEAR_DUPLICATE_RATIO` = `0.85` yields one finding: two spans of exactly
`MIN_DUPLICATE_LINES` lines and a rationale quoting the ratio. Spans are not
extended and no merged text is proposed.

**Known consolidation:** the per-skill end-of-session report block was the
first large cluster (SA-0MWY54QTA0082JQF); the shared prose lives in
[`skill/shared/skill-boilerplate.md`](../../skill/shared/skill-boilerplate.md)
and `tests/test_skill_boilerplate_docs.py` pins that no `near_duplicate` sits
inside a final-step section.

### 4.3 Non-essential work-item IDs (`nonessential_id`, `FIX_SAFE`)

`WORK_ITEM_ID_RE` = `\b[A-Z]{2,6}-\d[0-9A-Z]{8,}\b` (uppercase prefix of 2–6
letters, hyphen, digit then ≥8 ASCII alphanumerics, e.g. `SA-0MWGAYPMX002Z0VC`).

- One finding per matching ID per line: entry `text` is the **ID token**; the
  span covers the whole line (`start_line == end_line`).
- **Allow-list.** `DEFAULT_ALLOW_IDS` is empty: by default **no work-item ID is
  essential**, so every ID is removable noise. `--allow-id` preserves IDs
  (exact, case-sensitive). Plausible IDs are never inferred.
- **Stripping** (`--apply`, and every `proposed_text`): remove each
  non-allow-listed ID, then tidy — delete empty bracket pairs (`()`, `[]`,
  `<>`, `{}`), close whitespace before punctuation, collapse space runs, drop
  trailing whitespace. A line holding **nothing but traceability** (after
  removing list bullets `-`/`*`/`+`, ordered numbers `1.`/`1)`, task markers
  `[ ]`/`[x]`, blockquote `>` it has no alphanumeric) is dropped whole.
  Trailing-newline presence is preserved.

### 4.4 Workflow-comment noise (`workflow_comment`, `FIX_SAFE`)

`WORKFLOW_COMMENT_RULES` matches whole lines; one finding per matching line
with `text` and span set to the whole line. Rule order only affects the label
(first match wins):

| Label | Matches |
|---|---|
| `session-logging line` | A line containing `Session ID:` followed by a real session id (UUID or `herdr-<n>-<n>…`) and ` - <path>`. A documented placeholder (`Session ID: <pi_session_id>`) does **not** match. |
| `dispatch line` | Line starts with `Auto-dispatched by` (case-insensitive). |
| `claim-release line` | Line starts with `Claim released:`. |
| `implement status line` | Line starts with `implement started` or `implement complete` (case-insensitive). |
| `phase status line` | Line starts with `Start phase:` or `Finish phase:`. |
| `completion marker` | The whole line is exactly `Work committed to dev`. |

The rationale is fixed to `workflow-traceability comment line, not instruction`.

### 4.5 Documented elsewhere (`documented_elsewhere`, `FIX_SAFE` / `FIX_RECOMMENDATION`)

Cross-document shared blocks reuse the duplicate floors and whitespace
normalisation. Canonical targets, in priority order, are `AGENTS_GLOBAL.md`,
`AGENTS.md` and any `skill/<name>/SKILL.md`; the lowest-ranked occurrence is
kept and every other occurrence is reported.

- **Verbatim**: `fix_class = "safe"` — the referenced section is unchanged, so
  `--apply` may write the pointer.
- **Near-verbatim** (ratio ≥ `NEAR_DUPLICATE_RATIO` = `0.85` over raw window
  text): `fix_class = "recommendation"` — the target may have been edited.
- Proposed replacement: `> See <target> §<section>` (target's nearest heading at
  or above the matched line, leading `#` stripped).
- Covered cross-document `duplicate`/`near_duplicate` findings are suppressed.

### 4.6 Template section (`template_section`, `FIX_RECOMMENDATION`)

Scanned `skill/<name>/SKILL.md` documents are split into heading-delimited
sections. Sections under the same heading (whitespace-collapsed, case-
insensitive) whose normalised bodies are each ≥ `MIN_DUPLICATE_LINES` lines and
≥ `MIN_DUPLICATE_CHARS` chars are clustered when their `SequenceMatcher` ratio
is ≥ `NEAR_DUPLICATE_RATIO`. A cluster covering at least
`--template-min-skills` (default `DEFAULT_TEMPLATE_MIN_SKILLS` = `3`) distinct
skills yields one recommendation per participating section, proposing
`> See skill/shared/<heading-slug>.md §<heading>`. Sections already pointing
at `skill/shared/` or `skill-boilerplate.md` are skipped.

### 4.7 Oversized code block (`oversized_code_block`, `FIX_RECOMMENDATION`)

A fenced code block (``` or `~~~`, closed or running to EOF) with more than
`--max-code-lines` content lines (default `DEFAULT_MAX_CODE_LINES` = `20`) is
flagged with the fences in its span. Proposal: extract it to `scripts/` or a
reference doc and leave a short placeholder
`> See scripts/ or the skill reference for this <lang> block.`.

### 4.8 Commented-out code (`commented_out_code`, `FIX_RECOMMENDATION`)

Outside fenced code blocks, a contiguous run of comment-prefixed lines (`#`,
`//`, `/*`, `<!--`) whose remainder carries a code signature — a call `name(`,
assignment, bracket, comparison/arrow operator, `$var`, trailing `;`,
import/declaration, control flow with punctuation, or a shell command with an
option/argument — is one finding proposing deletion. Markdown headings and
prose comments without a signature are not flagged; a non-code line breaks a
run.

### 4.9 Body-description duplicate (`body_description_duplicate`, `FIX_SAFE`)

When a document begins with YAML frontmatter whose `description:` is restated
in the body's first paragraph (first non-blank prose block after frontmatter,
skipping headings), that paragraph is reported. Normalised verbatim equality is
always flagged; near-verbatim needs both sides ≥ `MIN_DUPLICATE_CHARS` and
ratio ≥ `NEAR_DUPLICATE_RATIO`. The frontmatter is what presents the skill, so
removal is `safe` with an empty `proposed_text`.

### 4.10 Reference-doc creep (`reference_doc_creep`, `FIX_RECOMMENDATION`)

For each scanned `skill/<name>/SKILL.md`, the linter **side-reads**
`docs/dev/<name>-skill-reference.md` under `--root` (read-only; never added to
the scanned set, so §3 scope and `--target` semantics are unchanged; missing
or undecodable references are skipped). Body blocks (frontmatter excluded)
reusing the duplicate floors that match a reference block verbatim or at
`NEAR_DUPLICATE_RATIO` are recommendations proposing removal.

## 5. Fix-class taxonomy and permission flow

| kind | `fix_class` | Auto-applied by `--apply`? | Action |
|---|---|---|---|
| `duplicate` | `safe` | **Yes** | Remove every copy after the first occurrence. |
| `nonessential_id` | `safe` | **Yes** | Strip the ID (and a traceability-only line) from the document. |
| `workflow_comment` | `safe` | **Yes** | Remove the workflow-comment line. |
| `near_duplicate` | `recommendation` | **No** | Report only; merging or shortening needs operator judgement. |
| `documented_elsewhere` | `safe` / `recommendation` | **Yes** (`safe` only) | Replace the copy with `> See <target> §<section>`. |
| `template_section` | `recommendation` | **No** | Collapse into a shared reference doc with a pointer. |
| `oversized_code_block` | `recommendation` | **No** | Extract to `scripts/` or a reference doc. |
| `commented_out_code` | `recommendation` | **No** | Delete the dead code. |
| `body_description_duplicate` | `safe` | **Yes** | Remove the restated first paragraph. |
| `reference_doc_creep` | `recommendation` | **No** | Remove the block the reference already holds. |

`requires_approval` is `true` exactly for `fix_class == "recommendation"`
(`FIX_RECOMMENDATION`). Permission flow: (1) run the default **dry run**
(writes nothing); (2) review each finding — file, section, line span, current
and proposed text, action, rationale and token saving; (3) **safe class** —
approve with `--apply` (safe fixes only) or edit by hand, then commit;
(4) **recommendations** are never modified automatically — explicit operator
approval per finding, then the operator edits; no flag applies them;
(5) re-run to confirm convergence (`EXIT_CLEAN`), then review the git diff. The
weekly scheduled run is a dry run and can never change a file.

## 6. Report schema

### 6.1 Text report

```
skill-linter report (dry-run)
root: /abs/path/to/repo
(dry-run: no files modified)

<path>:<start>-<end>  <kind>  [fix class: <safe|recommendation>]  section: <heading>
  current text:
    <each line of the finding text, indented four spaces>
  proposed text:
    <each line of proposed_text, or>
    (line removed)
  action: <what a fix would do>
  rationale: <why it was reported>
  token savings: ~<n> tokens (chars/4)
  approval: required — operator must approve; never auto-applied   # recommendations only

summary: <total> finding(s) — <safe> safe, <recommendation> recommendation, <applied> applied, <remaining> remaining, ~<total> tokens saved
```

`(dry-run: no files modified)` appears only for a dry run; an empty report
prints `no findings — clean`. An applied run's header reads
`skill-linter report (apply)` and reports the post-apply state. Text-report
findings are ordered by estimated `token_savings` descending (ties by
`(path, start_line, kind)`), surfacing the highest-yield cleanups first; the
JSON `findings` array keeps the canonical `(path, start_line, kind)` order.

### 6.2 JSON report

`schema_version` = `REPORT_SCHEMA_VERSION` = `1`; bumped only for an
incompatible shape change (adding a field is compatible).

| Key | Type | Meaning |
|---|---|---|
| `schema_version` | int | Report schema version (`"schema_version": 1`). |
| `root` | string | Resolved absolute root the scan ran against. |
| `dry_run` | bool | `true` when no file was written; `false` after an applied run. |
| `findings` | array | One entry per finding, in deterministic order. |
| `summary` | object | Counts — `total`, `safe`, `recommendation`, `applied`, `remaining`, `total_token_savings`. |

Finding entry:

| Key | Type | Meaning |
|---|---|---|
| `kind` | string | `duplicate`, `near_duplicate`, `nonessential_id`, `workflow_comment`, `documented_elsewhere`, `template_section`, `oversized_code_block`, `commented_out_code`, `body_description_duplicate` or `reference_doc_creep`. |
| `fix_class` | string | `safe` (`FIX_SAFE`) or `recommendation` (`FIX_RECOMMENDATION`). |
| `path` | string | Root-relative POSIX path of the first span. |
| `start_line`, `end_line` | int | 1-based inclusive line span of the first span. |
| `section` | string | Nearest Markdown heading at or above `start_line` (`## Usage`), or `(document top)`. |
| `text` | string | Finding text: duplicated block, ID token, workflow-comment line, or flagged section/code/paragraph; embedded newlines for multi-line findings. |
| `proposed_text` | string | What a fix would leave: block for duplicates; tidied line for an ID; pointer for documented-elsewhere/template/oversized; empty for workflow comments, body-description duplicates and reference-doc creep (rendered `(line removed)`). |
| `rationale` | string | Why the finding was reported (§4). |
| `token_savings` | int | Estimated tokens saved by the fix: `chars / 4` (`CHARS_PER_TOKEN` = `4`), floored at `0`; duplicates count removed copies, near-duplicates one copy, text fixes subtract the proposal. |
| `requires_approval` | bool | `true` exactly when `fix_class` is `recommendation`. |
| `action` | string | Human-readable remedy, e.g. `would remove duplicate copies, keeping the first occurrence`. |
| `spans` | array | Every instance, each `{path, start_line, end_line, text}` with original lines. For `nonessential_id` the span is the whole line, entry `text` the ID token. |

`summary` semantics: `total` = findings in this report (always the tree *after*
the run); `safe`/`recommendation` count each class; `applied` = `FIX_SAFE`
findings removed (`0` on a dry run); `remaining` equals `total`;
`total_token_savings` sums every entry's `token_savings`. The tables above
fully specify the payload; no separate example is kept (context-size focus).

## 7. Exit codes

| Constant | Code | Meaning |
|---|---|---|
| `EXIT_CLEAN` | `0` | No findings remain (clean tree, or `--apply` cleared every safe finding). |
| `EXIT_FINDINGS` | `1` | One or more findings are still reported. |
| `EXIT_ERROR` | `2` | Usage or scan error (bad threshold, missing/invalid target, non-UTF-8 file, unknown cron schedule). |

`--install-cron` success exits `0` on its own path (`EXIT_CRON_OK`) regardless
of what a scan would find — "cron line printed" is not "tree clean". Errors go
to stderr prefixed `lint_skills: error:` with an actionable remedy.

## 8. `--apply` safety contract

- **Read-only and dry-run by default.** Only explicit `--apply` writes;
  `--dry-run` overrides it, so the default and scheduled runs never write.
- **Safe-fix classes only.** `--apply` writes only `FIX_SAFE` findings: exact
  duplicate copies after the first, non-allow-listed IDs (and traceability-only
  lines), workflow comments, `safe` `documented_elsewhere` (unchanged target:
  pointer replaces the copy, taking precedence over a covered duplicate
  deletion) and `body_description_duplicate`. `FIX_RECOMMENDATION` findings
  (`near_duplicate`, near-verbatim `documented_elsewhere`, `template_section`,
  `oversized_code_block`, `commented_out_code`, `reference_doc_creep`) are
  never written.
- **Allow-list respected.** `--allow-id` IDs survive detection and stripping.
- **Only changed files are rewritten**, in place as UTF-8; no backups, temp
  copies or index files — git is the undo mechanism.
- **The report describes the result.** After writing, the tree is re-scanned;
  the report carries `dry_run: false`, `applied` and remaining findings, and
  the exit code reflects what is left (`0` clean, `1` recommendations only).
- **No surface growth.** Applying safe fixes may only shrink the measured
  context surface; a repo-level test asserts no component grows.

## 9. Weekly scheduling (`--install-cron`)

`--install-cron` takes an optional schedule; the only supported name is
`weekly` (also the default) = `CRON_SCHEDULE_WEEKLY` = `0 3 * * 1` (Mondays at
03:00 local cron time). The command **prints** the crontab line and exits; it
never calls `crontab`, never edits it, and must not claim the schedule is
active:

```
Weekly skill-linter dry-run crontab line (printed only; NOT installed — add it with `crontab -e`):

0 3 * * 1 cd /abs/path/to/repo && /usr/bin/python3 /abs/path/to/skill/skill-linter/scripts/lint_skills.py --dry-run --json >> /abs/path/to/repo/.worklog/skill-linter-cron.log 2>&1
```

- Root, interpreter (`sys.executable`) and script paths are resolved absolute
  and shell-quoted with `shlex.quote` when needed.
- The scheduled run passes `--dry-run --json`, appending one JSON report to
  `<root>/.worklog/skill-linter-cron.log`; `cron_line(root, script,
  log_path=None)` is the library helper (`log_path` overrides the location).
- Installation is the operator's step: add the line with `crontab -e`, save,
  confirm with `crontab -l`; until then the schedule is **not active** and
  neither the skill nor its report may claim otherwise. An unknown schedule is
  a usage error (exit `2`) naming supported names.

## 10. Library API

`skill/skill-linter/scripts/lint_skills.py` is importable as `lint_skills`
(tests add `scripts/` to `sys.path`):

- `ScanConfig(min_lines, min_chars, include_near, near_ratio, allow_ids,
  max_code_lines, template_min_skills)` — frozen; validates `min_lines >= 2`,
  `min_chars >= 0`, `near_ratio` in `(0, 1]`, `max_code_lines >= 1`,
  `template_min_skills >= 2`, `allow_ids` an iterable of strings.
  `ScanConfig().scan(documents, reference_docs=…)` applies it; `reference_docs`
  maps a skill path to its side-read reference text (§4.10).
- `scan_documents(documents, *, allow_ids, include_near, min_lines, min_chars,
  near_ratio, max_code_lines, template_min_skills, reference_docs)` — run every
  detector over `{path: text}`.
- `discover_documents(root, *, targets=None)` — read the scope (§3);
  `discover_reference_docs(root, documents)` — side-read each skill's
  `docs/dev/<name>-skill-reference.md` without adding to scope.
- `scan_paths(root, *, targets=None, config=None)` — discovery + reference side
  read + scanning, the entry point the CLI wraps.
- Size detectors: `find_documented_elsewhere`, `find_template_sections`,
  `find_oversized_code_blocks`, `find_commented_out_code`,
  `find_body_description_duplicates`, `find_reference_doc_creep`.
- `estimate_tokens(chars)` / `token_savings_for(current_text, proposed_text)`
  (`CHARS_PER_TOKEN` = `4`).
- `find_duplicates(...)` raises `ValueError` when `min_lines < 2`.
- `apply_safe_fixes(documents, findings, *, allow_ids)` returns
  `{path: cleaned_text}` for changed documents and writes nothing.
- `build_report(...)`, `render_text_report(report)`,
  `render_json_report(report)` — reporting (§6); `cron_line(...)` and
  `main(argv)` — cron helper (§9) and CLI.

## 11. Contract ownership and verification

The reference, code and tests ship together. Pinned by:

- `skill/skill-linter/tests/test_lint_skills.py` — every detector, token-savings
  arithmetic and report ordering, fix classification, text/JSON report
  contract, `--dry-run`, `--apply`, `--target`, `--max-code-lines`,
  `--template-min-skills`, `--install-cron`, exit codes.
- `skill/skill-linter/tests/test_scan_scope.py` — default scope, `--target`
  expansion, `ScanConfig` defaults/validation, `scan_paths`.
- `skill/skill-linter/tests/test_reference_docs.py` — doc drift: every
  threshold, exit code, fix class, finding kind, workflow rule label, CLI flag
  and JSON report key the code exposes must appear here; README links this doc.

The skill's `SKILL.md` links this reference without duplicating its rule
tables. **Changing the contract:** update code, tests and this document
together; the doc-drift test fails until new rules, flags or fields are
documented. Bump `REPORT_SCHEMA_VERSION` only when an existing consumer breaks
(removed or retyped field); additive changes keep it.

## 12. Context budget

This reference is on-demand documentation, outside the pi startup context
measured by `docs/dev/context-budget.thresholds.json` (`AGENTS_GLOBAL.md`,
project `AGENTS.md`, skill frontmatter descriptions and the implement skill
body). The skill's own `SKILL.md` is measured only through its frontmatter
description (`skills_prose`), and `--apply` may never grow a measured component
(§8).
