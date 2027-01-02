---
name: refactor
description: "Detect and fix code smells. EXECUTE immediately when no ID (full scan); /skill:refactor <id> for session only. Use when refactor."
---

# Refactor

## ⚠️ Agent instruction: run immediately, never ask

`/skill:refactor` **without** an ID → run `python3 $(skill_path refactor)/scripts/refactor.py` **immediately**: full-project scan, auto-fix, smell detection and work-item filing. Do **NOT** ask what to refactor, which files to target, or how to proceed; report results when done.

`/skill:refactor <id>` → run `python3 $(skill_path refactor)/scripts/refactor.py <id>` — session-only analysis.

## Overview

Automated code-smell detection and remediation for agent-implemented code, run after implementation before the final commit.

- **Full-project scan** (no work-item ID): all project source files analysed for lint errors and code smells.
- **Session boundary** (with work-item ID): only files modified in the current session (git diff vs parent branch).
- **Hybrid detection**: linter-based mechanical checks combined with LLM design/architectural analysis.
- **Auto-fix**: auto-fixable linters (ruff, eslint) resolve mechanical issues in place before detection.
- **Pre-existing smells**: non-auto-fixable issues become Worklog items with structured REFACTOR comments (deduped by finding identity, see below).
- **Sync-first**: `wl sync --if-idle` runs first so analysis and work-item creation never race a stale local store.

### Architecture

```
refactor/
├── SKILL.md, __init__.py        # brief + package init
├── path_filters.py              # scan-scope filtering (external paths, .gitignore, exclude/include)
├── session_boundary.py          # git diff session boundary detection
├── smell_detection.py           # hybrid linter + LLM detection
├── workitem_creation.py         # work item creation (identity, dedupe — routes lookups through the shared finding-filing helper)
├── comment_injection.py         # structured REFACTOR comments
└── scripts/refactor.py          # main orchestration
```

## Scan scope

Only project code is analysed; both modes drop external paths before auto-fix and detection. Excluded at any depth: VCS/build/env/worklog dirs (`.git/`, `__pycache__/`, `build/`, `dist/`, `.venv/`, `venv/`, `.tox/`, `.eggs/`, `*.egg-info/`, `.worklog/`) and vendored/npm dirs (`node_modules/`, `vendor/`, `third_party/`, `third-party/`, `site-packages/`, `bower_components/`, `jspm_packages/`, `packages/`). `.gitignore` rules are honoured even for tracked files (one batched `git check-ignore --no-index --stdin -z`; git unavailable/not a repo → warning, remaining filters still apply). Project-owned directories (`skill/`, `command/`, `scripts/`, `pi-client/`, `tests/`, `src/`, …) always stay in scope; `packages/` defaults to external but can be re-included via `include`.

### Precedence (per candidate file)

1. **`include`** (`.refactor.json`) — wins over every exclusion: defaults, `exclude`, `.gitignore`.
2. Source-extension check (full-project only: `.py`, `.js`, `.jsx`, `.ts`, `.tsx`, `.mjs`, `.cjs`); session scans keep every touched file.
3. Default external/build directory exclusion (above).
4. **`exclude`** — additive to the defaults.
5. **`.gitignore`** via `git check-ignore`.

Full detail: [refactor-skill-reference](../../docs/dev/refactor-skill-reference.md#scan-scope--which-files-are-analysed).

## Worklog sync

`wl sync --if-idle` runs first via the shared `worklog_sync` helper: **lock-aware** (another sync in progress → skip, exit 0), **non-fatal** (offline, unborn-HEAD, author-gate or lock-contention failures log a warning and continue; exit-code semantics unchanged), skipped gracefully when no `.worklog` context resolves. Pass `--no-sync` to skip (offline or deterministic runs).

**Ownership:** every filed work item is created in the repository [whose code
its acceptance criteria will change](../../docs/dev/work-item-ownership.md) —
never blindly in the cwd store. Work-item creation resolves the owning store
through the shared [`resolve_creation_target`](../shared/work_item_ownership.py)
helper (from the finding's repository root or owning file path) and passes
`--worklog-dir`; unresolved ownership falls back to the current repository's
store with a warning. A child created under `--parent` inherits the parent
item's repository, and an item discovered in another repository's work records
`discovered-from:<origin-id>`. Procedure:
[work-item-ownership.md](../../docs/dev/work-item-ownership.md).

## When To Use

- Post-implementation quality check in the implement workflow.
- Manually via `/refactor <work-item-id>` — session changes only.
- **Without** a work-item ID — complete full-project scan for lint errors and refactor opportunities.
- Integrated into CI/CD pipelines for automated code-quality gates.

## Verification

Refactoring changes must be verified against the full project test suite before completion — run via the [test skill](../test/SKILL.md) (`/skill:test`, run → triage → evaluate → loop until green), so fixes do not silently break behaviour.

## Status Management

With a work-item id, the shared `StatusLifecycle` context manager manages status: **on entry** `in_progress`; **on success** and **on error** the original status is restored (`restore_on_exit=True` — this read-only skill never advances the item to `completed`, which wl only allows for `in_review`/`done` stages). Stage is never modified; the item is never left `in_progress` when the script exits. `--dry-run` skips status management entirely.

## Invocation

```bash
python -m skill.refactor.scripts.refactor [<work-item-id>] [--no-llm] [--no-linter] [--dry-run] [--json] [--parent-branch <branch>] [--config <path>] [--no-sync]
```

| Invocation | Scan scope | Status management |
|---|---|---|
| no args | **Entire project** — every source file | None |
| `<work-item-id>` | Session changes only (git diff) | `StatusLifecycle` |
| `--dry-run` | **Entire project** (same as no args) | None |

A `<work-item-id>` without `--dry-run` manages status via `StatusLifecycle`; otherwise a full-project scan runs without status interaction.

## Output

Report titled `=== <project_name> Refactor Report ===` (`<project_name>` from `.worklog/config.yaml`'s `projectName`, falling back to the project directory name); includes files analyzed, smells detected, smells fixed, work items created, REFACTOR comments injected. `--json` emits a structured dict instead; `--dry-run` renders the same heading without making changes.

### A zero-smell report says which detectors ran

The report carries a `Detectors:` line (and a `detectors` section in `--json`) naming every detection pass and its state, because a scan whose detectors were all inert is **not** a clean scan:

| State | Meaning |
|---|---|
| `ran (N findings)` | The pass executed over the scanned files. |
| `no_llm` | `--no-llm` excluded the pass. |
| `no_client` | No LLM client is configured (none ships with the framework). |
| `rules_disabled` | The LLM pass is disabled in `.refactor.json`. |
| `linter_disabled` | `--no-linter` (or `linter.enabled: false`) excluded the pass. |
| `linter_unavailable` | A covered language was present but no linter executed. |
| `no_matching_files` | No scanned file belongs to a language a linter covers. |

`0 of 2 detectors ran: linter — linter_unavailable; llm — no_client` is the shape of the line. The wording `No code smells detected after auto-fix` is reserved for a run in which **at least one detector executed**; when none did, the run reports that no detector executed and names each reason, so a surviving zero is never mistaken for quality evidence. Project-local linter resolution is covered by [Linter probe order and skip reporting](#linter-probe-order-and-skip-reporting) below; this contract only records what the probe already decides.

### Linter probe order and skip reporting

`probe_linter` resolves each linter in one fixed order — project-local `node_modules/.bin/<linter>` → `PATH` → unavailable — network-free and without spawning a subprocess. The project-local walk starts at the scan root and climbs to the enclosing git worktree (or the filesystem root when there is none), so a linter pinned as a devDependency always wins over a different binary on the runner's `PATH`.

The same probe gates every runner, including the auto-fix pass (`auto_fix_files`): it probes from the scan root (the common parent of the scanned files) and runs the resolved project-pinned binary directly — eslint uses the resolved `node_modules/.bin/eslint` instead of `npx eslint` — while repositories without a project-local linter keep the previous command shape. A linter the probe cannot resolve is recorded as `linter_unavailable` rather than silently doing nothing.

The `--json` report carries two additive linter sections: `linters` (every linter probed, with `linter`, `families`, `files`, `status`, `reason`, `source`, `command` and `phase`) and `skipped` (only the linters that did not run, with `linter`, `families`, `files`, `reason` and `phase`), alongside the two summary counters `summary.linters_ran` and `summary.linters_skipped`. The human-readable output prints the same information as `Linters ran:`, `Linters probed:` and `Skipped:`.

| `skip` reason | Meaning |
|---|---|
| `linter_unavailable` | The probe resolved no project-local binary and none on `PATH`. |
| `no_matching_files` | No scanned file belongs to a language the linter covers. |
| `config_missing` | The linter ran but could not find its configuration (e.g. eslint). |
| `linter_disabled` | `--no-linter` (or `linter.enabled: false`) excluded the whole linter pass. |

**A skipped linter is never a clean result.** A zero-finding report always names the linters that ran and the ones that were skipped with their reason, so `0 smells` alongside `linters_ran: 0` is not evidence of quality — read the `skipped` section before describing a scan as clean.

The probe contract itself (resolution order and the additive result keys `name`, `available`, `source`, `command` and `reason`) is documented in the module docstring of the `code_review` package's `detection` module and its canonical `code-review` copy; the runner-level `skip` payload is documented in the matching `linter_runner` module pair.

## Configuration

| Flag | Description |
|------|-------------|
| `--no-llm` | Linter-only detection |
| `--no-linter` | LLM-only detection |
| `--dry-run` | Show what would change, change nothing |
| `--json` | JSON output |
| `--parent-branch <branch>` | Parent branch for diff (default: dev) |
| `--config <path>` | Custom `.refactor.json` |
| `--no-sync` | Skip the initial `wl sync` |

`.refactor.json` (project root; auto-discovered, or `--config`):

```json
{
  "linter": { "enabled": true, "severity_overrides": {} },
  "llm": { "enabled": true, "model": "default", "temperature": 0.1, "max_tokens": 2000 },
  "severity_mapping": { "critical": "high", "high": "high", "medium": "medium", "low": "low" },
  "smell_types": ["unused_import", "unused_variable", "complex_function", "magic_number",
    "duplicate_code", "long_method", "god_class", "feature_envy", "shotgun_surgery"],
  "exclude": ["src/generated", "*.min.js"],
  "include": ["packages/my-app-package"]
}
```

### Path filters (`exclude` / `include`)

`exclude` — extra directories/globs, **additive** to the built-in defaults. `include` — re-include, **overrides** the defaults, `exclude` and `.gitignore` for matched paths. Entries may be directory names (`vendor`), directory paths (`src/legacy`), whole-path globs (`src/generated/**`, `*.min.js`) or component globs (`packages`); slash-free entries match at any depth. Both optional — omit for default behaviour (existing configs need no change).

## Smell Types

| Code / Type | Description | Detection | Severity |
|---|---|---|---|
| F401 | Unused import | Linter | Critical |
| F841 | Unused variable | Linter | Critical |
| E302 | Missing blank lines | Linter | High |
| C901 | Complex function (mccabe) | Linter | Low |
| unused_function | Function defined but never called | LLM | Medium |
| magic_number | Numeric literal without named constant | LLM | Low |
| god_class | Class with too many responsibilities | LLM | High |
| feature_envy | Method overly interested in another class | LLM | Medium |
| shotgun_surgery | Single change requires many file modifications | LLM | Medium |
| scene-gym divergence | Game scenes and Gym Scenes implementing different functionality — they must remain functionally equivalent; divergence indicates a bug in one or both implementations. Cross-references the [test-writing-guidelines.md](../shared/test-writing-guidelines.md) anti-patterns "Self-Referential Simulations" and "Duplicates of Existing Core Coverage" | Compare functionality between gym scene tests and their corresponding game scene tests (LLM review) | High |
| inappropriate_intimacy | Classes that know too much about each other | LLM | Medium |

## Finding identity and dedupe

Filing and duplicate lookup for generated findings route through the shared identity-aware filing helper (`$(skill_path shared)/finding_filing.py` — `file_finding` is the single filing entry point for all producers, SA-0MYASQLQF008GR9L); `workitem_creation.py` is the refactor producer and delegates its identity lookup to `shared.finding_filing.find_existing_finding` rather than performing its own duplicate search.

Every work item filed for a detected smell carries a **machine-readable identity** `(<rule/smell code>, <repository-relative path>)` so a later scan recognises the same smell instead of filing a clone. The identity is **line-free** — never a line number, an absolute path or a worktree prefix — so a moved line, a different worktree root or a truncated title cannot produce a fresh identity. New items embed markers near the top of the description: `Refactor-Finding-Key: <code>:<path>`, `Refactor-Fingerprint: <sha256>`, `Refactor-Verification-Command: <exact linter command>`, `Refactor-Affected-Lines: <n>, <m>`. When `/skill:intake` later refines such an item it carries the `Refactor-Finding-Key:`, `Refactor-Fingerprint:` and `Refactor-Affected-Lines:` lines verbatim into the new description (preserve, never synthesise — see [intake marker preservation](../../docs/dev/intake-skill-reference.md#refactor-marker-preservation)).

- **Duplicate prevention**: delegated to the shared filing helper (`find_existing_finding`): one `wl list "Refactor-Finding-Key:" --json` lookup, then one `wl list --tags Refactor --json` **legacy-fallback** lookup (a marker-only query can never return a marker-less item). A marker-less candidate — e.g. one `/skill:intake` rewrote and whose markers are gone — is matched through its reconstructed `<code>:<path>` identity from, in precedence order: the structured `- **Code:**` / `- **File:**` fields, the `## Code Smell:` heading plus `- **File:**`, and the `Refactor: <smell> in <path>` title; both halves must be established or the candidate is a non-match. The reconstructed identity is compared **exactly** (no substring matching anywhere); a marker-carrying item is always matched via its marker and legacy items are matched but **never rewritten** to add markers (read-only); terminal items ignored; the legacy lookup is best-effort — a failing or slow `wl` call logs and reports no match (fail-open, so a genuinely new finding is still filed); repeated identities in one batch grouped into a **single** item with unioned lines. The legacy parser is shared with `consolidate_duplicates.py` (`parse_legacy_item_identity`) so the guard and the tool cannot drift.
- **Repeat findings**: never a new item — genuinely new lines append a `Refactor-Repeat:` comment via `wl comment add`; identical line sets are a silent dedupe; existing items are never mutated.
- **Re-verify stale findings**: `python3 $(skill_path refactor)/scripts/reverify.py [--apply|--json]` (dry-run default) re-runs the recorded verification command and closes only provably stale findings (`no-longer-reproduces`, `target-gone`); `unverifiable` and `still-reproduces` are reported/untouched; attribution-only; never silent; idempotent; cron-safe. Each command runs from the **finding's project root** — the nearest ancestor of the target carrying a project marker (`pyproject.toml`, `ruff.toml`, `.ruff.toml`, `setup.cfg`, `setup.py`), falling back to the repository root — and the target argument is translated to an absolute path so a nested sub-project's `--isolated` first-party detection matches where the finding was filed; the chosen directory is recorded in the `Reverify-Evidence:` comment.
- **Backlog consolidation**: `python3 $(skill_path refactor)/scripts/consolidate_duplicates.py [--apply]` collapses legacy clones onto the oldest open canonical (unions affected lines, comments `superseded by <canonical>`, closes); audit `needsProducerReview` chores are reported and cross-referenced, never auto-closed. Duplicate closure here uses the legacy `wl close` path until the ContextHub canonical duplicate-closure primitive (`WL-0MY632WG50089I1A`) lands — see the [canonical duplicate-closure guidance](../../docs/dev/intake-skill-reference.md#canonical-duplicate-closure).
- **Cross-family twin suppression**: creation is suppressed when the `(rule, path)` identity matches an open audit false-positive chore (`wl list "candidate false positive" --json`); audit chores are never closed or mutated; in reverse, the audit producer embeds a `Refactor-Twin: <refactor-item-id>` cross-reference when identities match.

Full detail: [refactor-skill-reference](../../docs/dev/refactor-skill-reference.md#finding-identity-and-dedupe).

## REFACTOR Comments

Pre-existing smells get a structured comment (delimiters vary by file type — `#` Python, `//` JS/TS, `<!-- -->` HTML/Markdown):

```
<!-- REFACTOR-<work-item-id>
smell: <type>
severity: <level>
description: <text>
-->
```

## Error Handling

Missing git repo → empty session; no linter → LLM-only fallback; no LLM client → linter-only fallback; file permission errors → skip file + log warning; binary files → handled gracefully.

## Related Skills

- [Implement](../implement/SKILL.md) — Integrated refactor step
- [Code Review](../code-review/SKILL.md) — Complementary code-quality skill
- [Refactor skill reference](../../docs/dev/refactor-skill-reference.md) — full scan-scope, config and dedupe detail
- [Tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result

## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name refactor --headline "<1-3 sentence headline summary>" --ac "Code smells detected across changed scope | smell report | met" --ac "Refactoring plan drafted and reviewed | plan note | met" --ac "Changes applied and verified | diffs/tests | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```
