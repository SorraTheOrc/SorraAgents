# Refactor skill reference

Deep-detail reference for the [refactor SKILL.md](../../skill/refactor/SKILL.md).
The operational brief carries only the rules; this page holds the full
scan-scope contract, the worklog-sync and status-management detail, the output
and configuration contracts, and the complete finding-identity and dedupe
machinery (identity definition, markers, duplicate prevention, re-verification
sweep, backlog consolidation and cross-family twin suppression).

Relocated from `skill/refactor/SKILL.md` by SA-0MWY53QKY0059DLX (child of
SA-0MWXB2WIY007JGC5, "Review all SKILL.md files"); the size accounting and
no-regression evidence live in
[refactor-skill-size-reduction-report.md](refactor-skill-size-reduction-report.md).

## Scan scope — which files are analysed

The refactor skill analyses **only code that belongs to the project**. Both
scan modes (full-project and session-boundary) drop external paths before
auto-fix and detection, so the report, the work items, and the injected
`REFACTOR` comments never mention code the project does not own.

Excluded by default, at **any depth**:

| Group | Directory names / patterns |
|---|---|
| VCS, build output, environments, worklog state | `.git/`, `__pycache__/`, `build/`, `dist/`, `.venv/`, `venv/`, `.tox/`, `.eggs/`, `*.egg-info/`, `.worklog/` |
| Vendored code and npm-installed packages | `node_modules/`, `vendor/`, `third_party/`, `third-party/`, `site-packages/`, `bower_components/`, `jspm_packages/`, `packages/` |

In addition, **`.gitignore` rules are honoured even for tracked files** (a
vendored file that was force-added but is gitignored is still excluded). This
uses one batched `git check-ignore --no-index --stdin -z` call; when git is
unavailable or the directory is not a git repository, a warning is logged and
the remaining filters still apply.

Project-owned directories (`skill/`, `command/`, `scripts/`, `pi-client/`,
`tests/`, `src/`, …) always stay in scope.

`packages/` is treated as npm-installed/external by default. A monorepo that
keeps its own source there can re-include it (see
[Path filters](#path-filters-exclude--include)).

### Precedence

Path decisions are applied in this order for each candidate file:

1. **`include`** (from `.refactor.json`) — an explicit re-include wins over
   every exclusion, including the defaults, `exclude`, and `.gitignore`.
2. Source-extension check (full-project scans only: `.py`, `.js`, `.jsx`,
   `.ts`, `.tsx`, `.mjs`, `.cjs`). Session scans keep every touched file so
   non-source changes are still reported.
3. Default external/build directory exclusion (table above).
4. **`exclude`** (from `.refactor.json`) — additive to the defaults.
5. **`.gitignore`** filtering via `git check-ignore`.

## Worklog sync

Before doing anything else, the script runs `wl sync` (via the shared
`worklog_sync` helper) so the local store includes remote
changes. This prevents duplicate `REFACTOR` work items and stale analysis.

- The sync is **lock-aware**: it passes `--if-idle`, so if another sync is in
  progress the command skips (exit 0) instead of blocking and piling up.
- The sync is **non-fatal**: offline, unborn-HEAD, author-gate, or
  lock-contention failures log a warning and the script continues with local
  data. The script's exit-code semantics are unchanged.
- When no `.worklog` context is resolvable the sync is skipped gracefully.
- Pass `--no-sync` to skip the sync entirely (offline or deterministic runs).

## Status management

The refactor script manages work item status automatically via the shared
`StatusLifecycle` context manager when invoked with a work-item-id.

- **On entry:** Status is set to `in_progress`
- **On success:** Original status is restored (`restore_on_exit=True` — this
  read-only skill never advances the item to `completed`, which wl only
  allows for `in_review`/`done` stages)
- **On error:** Status is restored to its original value

No manual `wl update --status` commands are needed — the script handles
lifecycle transparently. Stage is NOT modified by this skill. The item is
never left in `in_progress` when the script exits.

> In `--dry-run` mode, status management is skipped entirely, since no
> changes are being made and no work item context is expected.

## Invocation modes

| Invocation | Scan scope | Status management |
|---|---|---|
| `refactor.py` (no args) | **Entire project** — every source file | None |
| `refactor.py <work-item-id>` | Session changes only (git diff) | `StatusLifecycle` |
| `refactor.py --dry-run` | **Entire project** (same as no args) | None |

- If a `<work-item-id>` is provided and `--dry-run` is not set, the script
  will manage the work item's status using `StatusLifecycle`.
- If no `<work-item-id>` is provided or `--dry-run` is set, the script runs a
  full-project scan without any work item status interaction.

## Output

A human-readable report titled `=== <project_name> Refactor Report ===`,
where `<project_name>` is resolved from `.worklog/config.yaml`'s
`projectName` key (falling back to the project directory name). The report
includes: files analyzed, smells detected, smells fixed, work items created,
REFACTOR comments injected.

The `--json` flag outputs a structured JSON dict instead of the
human-readable report. The `--dry-run` flag renders the same
`=== <project_name> Refactor Report ===` heading without making any changes.

### Detection-pass reporting (PH-0MXHE41L4007F9T7)

A zero-smell result is only evidence when a detector actually ran, so every
pass records its state and the report surfaces it — a `Detectors:` line in the
human report and an additive `detectors` section in `--json`:

```json
"detectors": {
  "linter": {"ran": false, "reason": "linter_unavailable"},
  "llm": {"ran": false, "reason": "no_client"}
}
```

A pass that executed carries `{"ran": true, "findings": <count>}`; a pass
that did not carries `{"ran": false, "reason": <code>}`. The reason codes are
shared with the sibling linter-reporting work (`linter_disabled`,
`linter_unavailable`, `no_matching_files`) plus the LLM pass's three
(`no_llm`, `no_client`, `rules_disabled`), so `--no-llm` can never be read as
"no LLM configured".

`No code smells detected after auto-fix` is logged only when at least one
detector executed. When none did, the run logs a `No detector executed …`
warning carrying the rendered state (`0 of 2 detectors ran: linter —
linter_unavailable; llm — no_client`) instead, and the human summary prints
the same line. The existing report keys and their consumers are unchanged; the
section is purely additive.

The detection engine keeps `detect_smells()` returning a plain `list[dict]`;
`detect_smells_with_state()` is the additive counterpart that also returns the
per-pass state, and `run_smell_detection()` exposes it to the pipeline through
an optional `detectors` out-parameter.

## Configuration

### Command-line flags

| Flag | Description |
|------|-------------|
| `--no-llm` | Disable LLM-based detection (linter only) |
| `--no-linter` | Disable linter detection (LLM only) |
| `--dry-run` | Show what would be changed without making changes |
| `--json` | Output results in JSON format |
| `--parent-branch <branch>` | Override parent branch for diff (default: dev) |
| `--config <path>` | Path to custom `.refactor.json` config file |
| `--no-sync` | Skip the initial `wl sync` (offline/deterministic runs) |

### Path filters (`exclude` / `include`)

Two optional keys control the scan scope (see
[Scan scope](#scan-scope--which-files-are-analysed) for the defaults):

| Key | Effect |
|---|---|
| `exclude` | Extra directories/globs to exclude. **Additive** to the built-in defaults. |
| `include` | Directories/globs to re-include. **Overrides** the defaults, `exclude`, and `.gitignore` for the matched paths. |

Entries may be directory names (`vendor`), directory paths (`src/legacy`),
whole-path globs (`src/generated/**`, `*.min.js`), or component globs
(`packages`, `*.generated.ts`). Slash-free entries match at any depth. Both
keys are optional: a config file without them keeps the default behaviour, so
existing config files need no change.

```json
{
  "exclude": ["src/legacy", "*.min.js"],
  "include": ["packages/my-app-package"]
}
```

## Finding identity and dedupe

Every work item the refactor skill files for a detected smell carries a
**machine-readable finding identity** so a later scan recognises the same
smell instead of filing a clone.

### Identity definition

The identity of a finding is:

```
(<rule/smell code>, <repository-relative path>)
```

- The **rule/smell code** is the finding's `code` (e.g. `S112`, `F401`), or
  its `smell_type` when no code is present.
- The **path** is always repository-relative, normalised with the shared
  `_repo_relative_path` helper. An absolute path, a `.worklog/worktrees/**`
  prefix, and the line number are **never** part of the identity. The same
  file scanned from an implement worktree and from the main checkout therefore
  has one identity.
- The identity is written as `<code>:<path>` and split on the **first** colon.
  File paths containing a colon are out of scope (matching the audit-side
  `CFP-Chore-Key` precedent).

### Description markers

Newly filed items embed the identity near the top of the description, so
listing truncation cannot hide it:

```
Refactor-Finding-Key: <code>:<repository-relative path>
Refactor-Fingerprint: <sha256>
Refactor-Verification-Command: <exact linter command>
Refactor-Affected-Lines: <n>, <m>
```

- `Refactor-Finding-Key` is the exact identity the pre-creation guard matches.
  The code-quality epic generator emits the same marker and key shape
  (`<rule>:<repository-relative path>`, line excluded) and the shared parse
  path also accepts the code-quality title format
  (`[SEVERITY] <path>[:<line>] — <message> (<RULE>)`) and structured
  `**File**` / `**Code**` fields, so `consolidate_duplicates.py` collapses
  legacy code-quality duplicates together with marker-carrying items
  (SA-0MX61QKFQ0063C93 AC6).
- `Refactor-Fingerprint` is the **sha256** of the target file's bytes, a NUL
  separator, and the rule code. It changes when the file content or rule
  changes and is stable otherwise; the path is not hashed, so worktree and
  main-checkout scans agree. Re-verification consumes
  this value to decide whether a finding still reproduces.
- `Refactor-Verification-Command` is the exact command a later sweep re-runs
  to reproduce the finding, e.g.
  `ruff check --isolated --select S112 src/x.py`. It is recorded only for
  ruff-derived findings; an LLM smell or an eslint rule cannot be re-run, so
  it records none and the sweep reports it `unverifiable` (never guesses).
- `Refactor-Affected-Lines` is the full, deduplicated, sorted list of observed
  lines. It is preserved when duplicates are consolidated so line-level
  reporting survives grouping.

### Duplicate prevention

Two guards run before an item is created. The source-file `REFACTOR-<id>`
comment guard suppresses a smell only while a comment matching its smell type
points at a **non-terminal** work item: it extracts the work item ID from
each matching marker (`group(1)`) and resolves their lifecycle with a single
batched `wl list "Refactor-Finding-Key:" --json` call. Markers pointing at
`completed`, `deleted` or unknown items no longer suppress a live smell, and
a failed lookup fails open (the smell is filed).

For the worklog identity guard, before creating an item the skill makes
**one** lookup:

```bash
wl list "Refactor-Finding-Key:" --json
```

It parses every marker locally, ignores terminal (`completed`/`deleted`)
items, normalises the paths, and compares the identity **exactly** — there is
no substring matching anywhere. A re-found smell at a new line, from a
different worktree, or with a truncated title still matches its existing item.

When a batch run detects the same identity more than once, the findings are
grouped into a **single** item whose `Refactor-Affected-Lines` marker is the
union of every occurrence.

### Repeat findings: occurrence comments, never new items

A smell re-found on an existing open identity is a **repeat**, not a new
finding:

- **No new work item** is ever created for a repeat. The pre-creation guard
  returns the existing item's id.
- **Genuinely new lines** (not already present in the existing item's
  `Refactor-Affected-Lines`) are recorded by appending a comment via
  `wl comment add`:

  ```
  Refactor-Repeat: <code> in <path> — lines <n>, <m>
  ```

- **Identical line sets** (a re-scan of the exact same finding) are a silent
  dedupe: nothing is appended, nothing is mutated — comment volume is
  bounded by real re-occurrence, not by every scan.
- The existing item's title, description identity marker and content
  fingerprint are **never touched** by a repeat. The occurrence record lives
  in comments so re-verification can rely on a stable record.

### Re-verifying stale findings

A filed finding does not stay valid forever: the target file can be deleted,
or the diagnostic can stop firing after a refactor. The re-verification sweep
re-checks every linter-derived item against the current tree and closes only
the ones it can prove are stale — so the backlog means "work that still needs
doing".

```bash
python3 $(skill_path refactor)/scripts/reverify.py          # dry run (default)
python3 $(skill_path refactor)/scripts/reverify.py --apply  # close stale items
python3 $(skill_path refactor)/scripts/reverify.py --json   # machine output
```

Per item it re-runs the recorded `Refactor-Verification-Command`
(`Audit-Verification-Command` for audit chores, or a derived
`ruff check --isolated --select <RULE> <path>`) and classifies it. The command
runs from the **finding's project root** — the nearest ancestor of the target
file (bounded by the repository root) that contains a project marker
(`pyproject.toml`, `ruff.toml`, `.ruff.toml`, `setup.cfg` or `setup.py`),
falling back to the repository root when none exists. Because `--isolated`
disables configuration and ruff derives first-party detection from the cwd, a
nested sub-project's I001 only reproduces from that sub-project's root; the
target argument is therefore translated to an absolute path when the cwd
changes (an unmatched path token keeps the previous repository-root behaviour,
fail safe). The chosen directory is recorded in the `Reverify-Evidence:`
comment, and the finding identity (`Classification.path`) stays
repository-relative.

### Curated ruff config and deterministic rule selection

The project commits a root `ruff.toml` with an explicit curated
`[lint] select` (`E4`, `E7`, `E9`, `F`) and `[lint.isort] known-first-party`
entries, so the refactor scanner's ruff pass reads a stable rule set instead of
whatever ruff's built-in defaults happen to enable in a given version
(SA-0MY3W8HZT006U9QQ). When a project has **no** explicit rule selection
(`select` / `extend-select` in `ruff.toml`, `.ruff.toml`, `pyproject.toml`
`[tool.ruff]`, or `setup.cfg` `[ruff]`), both shipped `linter_runner` copies
apply the deterministic fallback `--select E4,E7,E9,F`; an explicit project
selection is never overridden, and a `per-file-ignores`-only config still
receives the fallback so remediation-created ignores cannot re-expand the rule
set. Without this, an unfiltered scan under ruff 0.16+ reported 413 rules and
churned a stream of low-value false-positive chores.

| Classification | Meaning | `--apply` action |
|---|---|---|
| `still-reproduces` | the diagnostic still fires | **untouched** |
| `no-longer-reproduces` | 0 findings from the command | comment + close |
| `target-gone` | the target file no longer exists | comment + close |
| `unverifiable` | no safe command / non-ruff rule | untouched (reported) |

Safety:

- **Dry-run is the default**: without `--apply` the sweep makes ZERO worklog
  mutations and only reports what it would do.
- **Attribution only**: it touches items carrying a `Refactor-Finding-Key` /
  `Refactor: … in <path>` identity, a `[SEVERITY] <path>:<line> — … (<RULE>)`
  quality title, or an audit `CFP-Chore-Key` / `ruff <RULE> in <path>` title.
  Human-authored `bug`/`feature`/`epic` items are never touched.
- **Never silent**: each closure records a `Reverify-Evidence:` comment
  (classification, command, working directory, hits and fingerprints) and a
  close rationale; a failed comment blocks the close.
- **Idempotent**: closed items are terminal and skipped on the next run.

**Scheduling:** the command is cron-safe (dry-run by default). Add it to the
scheduled maintenance job, or run it ad hoc before a backlog review. Only add
`--apply` where automated closure of proven-stale findings is intended.

### Consolidating the historical duplicate backlog

The identity dedupe stops NEW duplicates, but the backlog accumulated while
dedupe was a substring match still holds clones. A one-off tool collapses it
using the same identity helper:

```bash
python3 $(skill_path refactor)/scripts/consolidate_duplicates.py          # dry run
python3 $(skill_path refactor)/scripts/consolidate_duplicates.py --apply  # collapse
```

- **Dry-run is the default**: groups are listed (canonical = oldest open
  item, then the duplicates) and ZERO worklog mutations occur; an accidental
  run is harmless.
- `--apply` keeps the canonical item, **unions** every member's affected
  lines into its `Refactor-Affected-Lines` marker (no diagnostic detail is
  lost), then comments each duplicate `superseded by <canonical> — duplicate
  identity` and closes it with that recorded reason.
- Audit-created false-positive chores that twin a consolidated identity are
  **reported and cross-referenced, never auto-closed** — they carry
  `needsProducerReview` by design.
- Re-running after `--apply` is idempotent: closed duplicates are terminal
  and no longer form groups. Both the modern `Refactor-Finding-Key` items and
  the legacy (pre-marker) structured items are consolidated; paths are
  normalised against the main checkout root, so worktree-prefix drift cannot
  split one identity into multiple groups.

### Cross-family twin suppression (audit false-positive chores)

The audit skill creator files `ruff <RULE> in <path>:<line> — candidate
false positive` chores for ruff diagnostics it deems false positives. The
refactor producer consults that family too, so the two producers cannot mint
blind twins for the same diagnostic:

```bash
wl list "candidate false positive" --json
```

The guard parses each audit chore's title, ignores the trailing line number,
normalises the path, and suppresses creation when the (rule, repository-
relative path) identity matches an open chore. Terminal (`completed`/
`deleted`) audit chores never suppress. The audit chore itself is **never**
closed or mutated — it carries `needsProducerReview` by design; only the
refactor creation is skipped.

In the reverse direction the audit producer consults open `Refactor-Finding-
Key` items (one lookup per run) before minting a chore and embeds a
`Refactor-Twin: <refactor-item-id>` cross-reference in the chore description
when the identity matches — the chore is still created (a producer decision
is required), but the twin is visible and linked.

## REFACTOR comments

When a pre-existing smell is detected, a structured REFACTOR comment is
injected:

```
<!-- REFACTOR-<work-item-id>
smell: <type>
severity: <level>
description: <text>
-->
```

Comment delimiters vary by file type — `#` for Python, `//` for JS/TS,
`<!-- -->` for HTML/Markdown.

## Error handling

- **Missing git repo**: Returns empty session (no files to analyze)
- **No linter**: Falls back to LLM-only detection
- **No LLM client**: Falls back to linter-only detection
- **File permission errors**: Skips file, logs warning
- **Binary files**: Handled gracefully
