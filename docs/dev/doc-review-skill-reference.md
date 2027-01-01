# Doc Review skill reference

> **Audience:** skill authors, release operators and project maintainers.
> **Purpose:** document the doc-review stage rules, severity rubric, rule
> table, report schema, extension contract, model resolution and release-mode
> contract.
> **Contract owner:** SA-0MXKA2863000NP9S (consumer: SA-0MXKAJC83003ZUAT).

Operational brief: [skill/doc-review/SKILL.md](../../skill/doc-review/SKILL.md).

## Invocation and exit codes

```bash
python3 $(skill_path doc-review)/scripts/doc_review.py [<work-item-id>] \
  [--path <doc-or-subtree>] [--report-only|--dry-run] [--release] \
  [--stages <a,b>] [--model <model>] [--inventory-file <path>] [--json] \
  [--root <dir>] [--no-commit]
```

`--path` (alias `--scope`) narrows the reviewed surface to one Markdown
document or a directory subtree while keeping the same stages: a directory
scope restricts the corpus to that subtree and enters at its own `README.md`
when present, otherwise at its shallowest document; a document scope enters at
that document. An unusable scope (missing path, non-Markdown file, directory
without Markdown) exits `1` naming the scope rather than silently reviewing
the whole project.

| Exit code | Meaning |
|---|---|
| `0` | Review completed (edit, report-only or release mode). |
| `1` | Fail-closed error: unreachable/malformed author model, invalid extension, worklog-immutability refusal, worktree refusal. |
| `2` | Usage error (argparse). |

## Stage rules

Stable stage ids (consumed by the ship documentation gate, so they never
change silently):

| Stage id | Inspects | Evidence | Severity |
|---|---|---|---|
| `structure` | README hub, doc-tree depth, naming, orphan/misplaced docs against the layout. | file, line, `LAYOUT-*` rule id. | critical for a missing hub; major for orphans/misplaced; minor for depth/naming. |
| `completeness` | Repository-derived capability inventory diffed against reachable docs and project required docs. | capability id, satisfying doc file/heading/anchor, `REQ-*` rule id. | critical for an undocumented capability; major for partial. |
| `duplication` | Duplicated blocks across reachable docs; names the canonical location to keep. | both file/line spans, quote, canonical path. | major for a verbatim duplicate; minor for a near-copy. |
| `conciseness` | Paragraph/sentence length, UK English spelling, scannability. | file, line, quote, `STYLE-LEN-*`/`STYLE-LANG-*`. | major for unreadable length; minor for nits. |
| `accuracy` | Broken internal links/anchors, escaping and absolute paths. | file, line, raw and resolved target, `STYLE-REF-01`/`LAYOUT-06`. | major. |
| `developer-docs` | Developer-reference metadata banners; code comments that narrate **how** instead of **why**. | file, line, missing metadata, `STYLE-META-01`/`STYLE-DOCS-01`. | minor for metadata; major for how-narrating comments. |

The completeness stage derives its capability inventory from repository
artefacts (skill directories, command documents, top-level scripts, package
scripts) — never from the docs — so an undocumented feature cannot pass by
being described only in the worklog. Each capability receives one of four
verdicts:

| Verdict | Meaning |
|---|---|
| `documented` | A user-facing entry reachable from `README.md` and a developer reference both exist. |
| `partial` | At least one obligation is met but the user-facing entry or the developer reference is missing. |
| `missing` | No reachable documentation mentions the capability (blocking). |
| `not-applicable` | Explicitly waived with a recorded reason in the extension or an inventory entry. |

When auto-discovery finds no capabilities, the inventory is `complete: false`
and the completeness stage reports that coverage cannot be claimed. Supply a
manual inventory with `--inventory-file <json>` or prompt the producer for
the capability list.

## Severity rubric

- **critical** — the documentation is unusable or a user-facing capability is
  undocumented; blocks a release gate.
- **major** — a reader is misled or must leave the docs to understand a
  feature (broken link, orphan document, duplicated block, missing developer
  reference).
- **minor** — style, metadata or naming polish that does not block.

## Rule table

| Rule id | Category | Rule | Default severity |
|---|---|---|---|
| `STYLE-VOICE-01` | style | Second person imperative for instructions. | major |
| `STYLE-VOICE-02` | style | Third person present tense for reference; active voice. | major |
| `STYLE-LANG-01` | style | UK English spelling (organise, behaviour, licence). | major |
| `STYLE-LEN-01` | style | Sentences average ≤ 25 words. | major |
| `STYLE-LEN-02` | style | Paragraphs ≤ 5 sentences, one idea each. | major |
| `STYLE-HEAD-01` | style | One H1, sentence case, hierarchy ≤ H3. | major |
| `STYLE-HEAD-02` | style | Audience/purpose banner on ambiguous documents. | minor |
| `STYLE-REF-01` | style | Descriptive link text; link canonical sections instead of restating. | major |
| `STYLE-CODE-01` | style | Fenced blocks with a language; runnable commands; placeholders marked. | major |
| `STYLE-ENUM-01` | style | Tables for >3 parallel facts, lists for sets, numbered steps. | minor |
| `STYLE-TERM-01` | style | Define acronyms; one term per concept; no marketing adjectives. | minor |
| `STYLE-DOCS-01` | style | Comments carry why; code carries how. | major |
| `STYLE-TIME-01` | style | Absolute ISO dates and explicit versions. | minor |
| `STYLE-META-01` | style | Developer references carry Audience/Purpose/Contract-owner metadata. | minor |
| `STYLE-FORB-01` | style | No duplicated blocks, stale screenshots, TODO-only sections, undefined jargon. | major |
| `LAYOUT-01` | layout | `README.md` is the single entry hub. | critical |
| `LAYOUT-02` | layout | One canonical in-repo file per topic. | major |
| `LAYOUT-03` | layout | kebab-case names; `<topic>-reference.md`, `<feature>.md`; dates only on ADRs. | minor |
| `LAYOUT-04` | layout | At most two directory levels under `docs/`. | minor |
| `LAYOUT-05` | layout | Every document reachable from `README.md` within two hops. | major |
| `LAYOUT-06` | layout | Relative in-repo links only. | major |
| `LAYOUT-07` | layout | Local assets live under `docs/assets/`. | minor |
| `LAYOUT-08` | layout | Skill docs at `skill/<name>/SKILL.md` plus `docs/dev/<name>-skill-reference.md`. | minor |
| `REQ-CAP-01` | required | User-facing entry reachable from `README.md` for every capability. | critical |
| `REQ-CAP-02` | required | `README.md` capability-table bullet per capability. | major |
| `REQ-CAP-03` | required | Developer reference in `docs/dev/` per capability. | major |
| `REQ-CAP-04` | required | CHANGELOG entries are generated, not hand-written. | minor |
| `REQ-PROJ-01` | required | `README.md` exists. | critical |
| `REQ-PROJ-02` | required | Getting-started documentation exists or is waived. | major |
| `REQ-PROJ-03` | required | Configuration reference exists or is waived. | major |
| `REQ-PROJ-04` | required | Contributing guide exists or is waived. | major |
| `REQ-PROJ-05` | required | Architecture overview exists or is waived. | major |
| `REQ-PROJ-06` | required | Release process exists or is waived. | major |
| `REQ-PROJ-07` | required | Security/secret-handling statement exists or is waived. | major |
| `REQ-PROJ-08` | required | Terminology/glossary exists or is waived. | minor |

## Report schema

`--json` prints one object:

| Field | Contents |
|---|---|
| `metadata` | `skill`, `project_root`, `scope` (empty for the whole project), `mode` (`edit`/`report-only`/`release`), `model` (`model` + `source`), `stages`, `extension_present`, `inventory_source`, `inventory_complete`, `generated_at`. |
| `stages` | Map of stage id → `{definition: {title, inspects, evidence, severity}, findings: [...], evidence_checked: [...]}`. |
| `completeness` | `verdicts`: per-capability `{id, name, kind, source, verdict, reason, evidence, obligations}`; `project_docs`: per-requirement verdicts. |
| `link_graph` | `entry`, `scope`, `nodes`, `edges`, `missing`, `broken_anchors`, `escaping`, `absolute_paths`, `external`, `orphans`, `tree`. |
| `summary` | `findings`, `by_severity`, `by_stage`, `verdicts` counts. |
| `edits` | Applied edits (`file`, `old_text`, `new_text`, `rule_id`) or, in report-only mode, proposed edits. |
| `changed`, `changed_files` | Whether the run wrote Markdown and which files. |
| `commit`, `work_item` | Commit `{hash, message, files}` and the associated `{id, created}`. |
| `push` | `{pushed, branch, hash}` after the dev push, or `{pushed: false, reason}` when nothing changed or release mode leaves the push to ship. |
| `gate` (inside the commit path) | Build and changed-scope test verdicts; a red gate refuses the commit. |
| `warnings` | Inventory or extension warnings. |

Each finding carries `stage`, `rule_id`, `severity`, `file`, `line`, `quote`,
`message`, optional `anchor`, and optional `proposed_edit`.

## Project-local extension

The skill resolves `.pi/skills_extensions/doc-review/` through the shared
resolver ([skill-extensions.md](skill-extensions.md)). Absence is a proven
no-op. `extension.json` is a JSON object supporting:

| Key | Effect |
|---|---|
| `style_rules` | Add new rules (`id`, `category`, `title`, `description`, `severity`). |
| `style_overrides` | Override an existing rule's description/title/category, or raise its severity. |
| `layout` | Override or add layout conventions (`max_docs_depth`, `max_link_hops`, `locations` merged by `id`). |
| `required_project_docs` | Add or override required project documents. |
| `capability_obligations` | Add capability obligations. |
| `allow_duplicates` | Allow intentional duplicates (`file` or `heading` plus a mandatory `reason`). |
| `not_applicable` | Waive a capability or required document (`id` plus a mandatory `reason`). |
| `extra_stages` | Add project-authored stages (`id`, `title`, `description`). |

**Additive only.** Forbidden keys (`remove`, `remove_rules`, `disable`,
`disable_rules`, `weaken`, `delete`, and the `remove_*` variants), severity
downgrades below a baseline rule, marking a baseline required document
optional, and making a baseline capability obligation optional all raise
`StyleExtensionError` — an extension can add or override project conventions,
never remove or weaken a baseline rule.

## Model contract

- Default model: `Local Proxy/author`; resolved model and source appear in
  `metadata.model`.
- Precedence: `--model` > `DOC_REVIEW_MODEL` > `LLM_MODEL` (the shared
  ship caller's variable, e.g. `LLM_MODEL=author`) > default.
- In-process calls use the keyless chat-completions caller
  (`skill/doc-review/scripts/llm_author.py`); the proxy's wire model is
  `author` (the `Local Proxy/` prefix selects the proxy).
- Spawned calls pin `pi -p --mode json --model "Local Proxy/author"`,
  mirroring the audit skill's pinning of `Local Proxy/plan`.
- **No silent fallback.** An unreachable model, non-2xx status, malformed
  response or empty content raises and exits `1` with the working tree
  restored from its pre-run snapshot.

## Commit gate and dev push

The default edit run orders its writes as **build → changed-scope tests →
commit → push**:

1. `git add` the changed Markdown.
2. Build: `npm run build` when the project's root `package.json` declares a
   `build` script; otherwise the build step is a recorded no-op.
3. Changed-scope test gate: the test skill's runner
   (`skill/test/scripts/run_tests.py --scope changed --json`), never an ad-hoc
   invocation. A missing runner fails closed.
4. Commit with the work-item association (`<id>: documentation review`).
5. Push `HEAD:refs/heads/dev` (never `main`). The push sets
   `WORKLOG_SKIP_PRE_PUSH=1` because the gate above already ran and the hook's
   `wl sync` refuses from a linked worktree.

A red build or test gate raises `DocReviewError` before any commit, so no
changed documentation can land unvalidated. `--no-commit` skips the gate, the
commit and the push (local experimentation only). `--release` commits without
pushing: the ship documentation gate owns the dev push in release mode.

## Work-item record

Each run with a work item records one comment carrying the review scope
(`--path`, or `README.md (whole project)`), the stages, the mode, the resolved
model, the finding counts by severity and stage, and the capability verdict
counts. Only comments and item creation are issued; fingerprinted fields are
never mutated. A clean run (no findings, no changed files) records no
comment, keeping a re-run over an unchanged tree a true no-op.

## Release mode and worklog immutability

`--release` is the one release-authorised exception to the worktree rule: the
`ship` skill owns the checkout and the Code Freeze marker blocks
`implement.py start` by design. In release mode the pass:

- commits documentation on the release checkout (message
  `<work-item-id>: release documentation review`) so the merge, build gate and
  full-suite gate include it;
- associates the pass with one work item (created as `--issue-type task` when
  omitted) and records the commit hash as a comment on it. When no work-item id
  is given, the item is filed through the shared identity-aware helper
  (`skill/shared/finding_filing.py`) under the project/scope identity
  `<DOC-REVIEW-RELEASE|DOC-REVIEW>:<scope path>` (`README.md` for a whole-project
  review): a repeated run for the same project/scope resolves the existing
  `Release documentation review` item and appends an occurrence comment instead
  of creating a duplicate;
- **refuses** any `wl` command that mutates work-item title, description or
  acceptance criteria (`wl update --title/--description/--acceptance-criteria/
  --ac`, mutating `wl ac` subcommands). Those fields are hashed by the audit
  content fingerprint, so a change would invalidate the audits gating the
  release. The refusal happens before the command reaches the worklog.

## Idempotency

A second consecutive run over an unchanged tree finds no findings, makes no
edit, produces no diff and creates no commit. The checkpoint restores every
Markdown file (including created and deleted ones) when any stage or author
call fails, so a failed pass never half-rewrites the docs.
