# Test skill SKILL.md reduction — summary report

Work item: SA-0MWY53KX1006AP8H ("Reduce test SKILL.md (28KB → target <17KB)").

## Size

| Measure | Value |
|---|---|
| Original size | 28,310 bytes |
| New size | 15,446 bytes |
| Reduction | 12,864 bytes (**45.4%**) |
| Target | < 17,000 bytes — **met** |
| Minimum (≥ 20%) | — **met** |

## What changed

`skill/test/SKILL.md` is now the agent-facing operational brief. The verbose
implementation detail that duplication of the deep reference had accumulated
was removed from the SKILL.md; the detail already lives in
`docs/dev/test-skill-reference.md` (which the SKILL.md now links) and, for the
live-repo guard, `docs/dev/test-isolation.md`. Nothing operational was dropped.

| Original SKILL.md content | New location / treatment |
|---|---|
| Suite-command resolution order (F2) and its five cases | Condensed to one line per case; full D3 authority table, notice schema and double-execution rules remain in `docs/dev/test-skill-reference.md` §1/§1.1 |
| Hidden project-local skill-test rationale (measured collection counts, `pytest_ignore_collect` behaviour) | Condensed to the operational rule; rationale remains in the reference §1.1 |
| D3 "project-local configuration stays authoritative" table | Pointer to the reference (table retained there) |
| `hidden_skill_tests_uncovered` notice schema | Condensed to the stable code; schema/`full_suite_notices()` remain in the reference |
| "No double execution" / "Full scope only" paragraphs | Condensed to one sentence each; detail in the reference |
| Cached-execution and hang/abort paragraphs | Condensed into one "Caching, concurrency and evidence" section |
| Concurrency-lane table, `slot_wait_seconds` rationale | Table kept (operational); calibration link and detail in the reference §0.5 |
| Scope-aware execution, TS import-graph, `vitestCommandTemplate`, deleted-path handling | Condensed; full detail in the reference §2 |
| "The gate's subject is the pushed commit" (gate-root/verdict/refused) | Condensed to its operational consequence; detail in the reference §0.4 |
| Live-repo mutation guard (snapshots, exclusions, attribution, reading a failure, direct-pytest guard) | Condensed; full rules in `docs/dev/test-isolation.md` §8.5 |

## Evidence no functional instruction was lost

1. **Doc-contract tests pass.** The SKILL.md still satisfies every assertion in
   `tests/test_test_skill_doc.py`, including the quiet pytest command
   (`pytest -q -r a --disable-warnings`), `npm --silent`, `check_or_create.py`,
   `evaluate_usefulness.py`, the pre-created follow-up work item, and the
   `Test execution policy` / `AGENTS_GLOBAL.md` /
   `tests/test_test_skill_directory.py` cross-references.
2. **Policy conformance gate passes.** `tests/test_test_skill_directory.py`
   (the Test execution policy gate) whitelists `skill/test/SKILL.md` as the
   runner docs; the retained command references remain infrastructure, not
   agent directives.
3. **Links resolve.** Every relative link in the SKILL.md resolves
   (`tests/test_skill_link_hygiene.py`), including the new deep-detail pointer
   to `docs/dev/test-skill-reference.md` and the shared
   `tool-output-budget`/`test-writing-guidelines` docs.
4. **No traceability noise.** The skill-linter reports **zero** findings for
   the SKILL.md (`skill/skill-linter/scripts/lint_skills.py --target
   skill/test/SKILL.md --json`: `total: 0`), confirming no work-item IDs and no
   duplicated blocks.
5. **Every relocated detail is documented.** Each removed passage was checked
   against `docs/dev/test-skill-reference.md` (or `docs/dev/test-isolation.md`
   for the mutation guard); the only missing detail, TypeScript import-graph
   expansion, was already implemented in code (SA-0MWHUVI5J005RQHZ) and the
   stale "descoped" note in the reference was corrected as part of this work.

## Verification

- `wc -c skill/test/SKILL.md` → 15,446 bytes.
- skill-linter on the SKILL.md → 0 findings.
- Relative-link check → 0 broken links.
- Changed-scope test gate (via `skill/test/scripts/run_tests.py`) → green.
