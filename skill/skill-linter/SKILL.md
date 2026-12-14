---
name: skill-linter
description: "Lint SKILL.md and AGENTS docs for duplicated content and traceability noise; apply safe fixes only. Use when: 'lint skills'."
---

# Skill Linter

Scan the repository's agent-instruction documents for duplicated content,
traceability noise and context-size bloat, report every finding with full
context, and apply only the clearly-safe fixes. Read-only by default; the
scheduled run is always a dry run. Findings carry estimated token savings so
the highest-yield body trims surface first.

## Triggers

- `/skill:skill-linter`
- "lint skills", "skill hygiene", "deduplicate SKILL.md"

## Invocation

Resolve the skill directory at runtime. Run
`python3 $(skill_path skill-linter)/scripts/lint_skills.py` (dry run by
default); `--apply` applies safe fixes only, `--json` emits the machine-readable
report, `--install-cron weekly` prints a cron line, and `--dry-run` overrides
`--apply`. `--target PATH` scans one file or directory instead of the default
scope; `--allow-id ID` preserves a work-item ID; `--min-lines`, `--min-chars`,
`--max-code-lines` and `--template-min-skills` tune the thresholds.

## Lint scope

The default scope is every `skill/<name>/SKILL.md` one level deep, plus
`AGENTS.md` and `AGENTS_GLOBAL.md` at the repository root. Nothing else is
scanned unless `--target` names it. Directory targets expand recursively over
the same document names.

## Detection rules

Three families of finding:

- **Duplicates** — blocks repeated within or across documents: exact copies
  are safe to remove; near-duplicates are recommendation-only.
- **Traceability noise** — non-allow-listed work-item IDs and workflow-comment
  lines.
- **Context-size bloat** — repeated template sections, oversized code blocks,
  commented-out code, restated descriptions and content in the skill reference.

The precise thresholds, heuristics, allow-list and report schema are defined
once in the [skill-linter reference](../../docs/dev/skill-linter-reference.md);
this brief does not restate them.

## Permission flow

1. Run the default dry run: it reports what would change and writes nothing.
2. Review each finding: file, section, line span, current/proposed text, fix class, rationale and token saving.
3. **Safe fixes** — approve by re-running with `--apply`, which removes duplicate
   copies, replaces unchanged cross-document copies with a pointer, removes a
   restated description, strips non-essential IDs and deletes workflow-comment
   lines. Commit the result.
4. **Recommendations** — near-duplicates, template sections, oversized code
   blocks, commented-out code and reference-doc creep are reported with full
   context and never modified automatically; edit by hand and commit.
5. Re-run until clean, then review the git diff.

## Weekly run

`--install-cron weekly` prints (never installs) a crontab line running a dry
run every Monday at 03:00 and appending a JSON report to
`.worklog/skill-linter-cron.log`. Install it with `crontab -e`; the schedule is
not active until then.

## Exit codes

- `0` — clean, or `--apply` cleared every safe finding.
- `1` — findings are still reported.
- `2` — usage or scan error (bad threshold, missing target, unknown schedule).

## Reference

- [Skill-linter reference](../../docs/dev/skill-linter-reference.md) — rule
  set, schema, exit codes, `--apply` contract and cron helper.
- `$(skill_path skill-linter)/tests/` — detector, scope, report/CLI and
  doc-drift tests.
