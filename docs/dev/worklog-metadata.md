# Worklog item metadata: issue types and tag vocabulary

Canonical metadata conventions for worklog items in this project. Applied and
recorded by **SA-0MX61W3W4001DAKF** (parent epic SA-0MX61PRVY002DCNU).

## Scope

The conventions apply to **open items** — items with `status` in
`open`, `blocked` or `in-progress` and no `deletedBy` tombstone. `completed` and
`deleted` items are deliberately not retrofitted when a convention changes.

## Issue types

Every open item must carry a non-empty `issue type` from the configured set:

| Type | Use for |
|---|---|
| `bug` | correcting incorrect or broken behaviour |
| `docs` | documentation-only work |
| `feature` | net-new capability or functionality |
| `task` | tests, refactoring, investigation, general-purpose work |
| `epic` | a large change decomposed into child items |
| `chore` | maintenance, configuration, dependencies, tooling |

The full decision guide lives in
[intake-skill-reference.md](intake-skill-reference.md#issue-type-decision-guide-full).
File new items with `wl create --issue-type <type>`.

## Tag vocabulary

Tags are lowercase kebab-case, except for the canonical form below and the
structural `discovered-from:<WORK-ITEM-ID>` provenance tags, whose ID suffix
keeps its natural upper case.

### Canonical forms and synonyms

| Canonical tag | Synonyms folded in | Notes |
|---|---|---|
| `Refactor` | `refactor` | Capitalised canonical form (majority usage, and the refactor skill's own items) |
| `test-infra` | `test-infrastructure` | Test-harness and test-infrastructure work |
| `test-skill` | `Tests`, `tests`, `test` | Test-work family: test authoring, verification and test-skill work |
| `chore` | `Chore` | Case-normalised to the issue-type vocabulary's form |

Distinct concepts that stay separate: `test-failure` (triage items filed by the
test skill), `test-gate` (dev-push gate artefacts), `test-cache` (audit
full-suite cache).

One-off topical tags (e.g. `merge-queue`, `assignee-release`,
`rca-2026-12-10-wl-hang`) are allowed; prefer reusing an existing tag before
inventing a new one. `discovered-from:<WORK-ITEM-ID>` tags are structural and
must not be renamed by hand.

### Using tags

- Read: `wl list --tags <tag> --json`
- Replace a whole tag list: `wl update <id> --tags "a,b,c"`

## Backfill record

The 2026-12-26 backfill (SA-0MX61W3W4001DAKF) applied these rules to the then-open
set only: 13 open items gained an `issue type`, and 9 open items had tag
synonyms normalised. The vocabulary and the applied mappings are also recorded
as a comment on SA-0MX61W3W4001DAKF. Known out-of-scope anomaly left in place:
completed item SA-0MMOMZCN914PK1C5 carries the typo `issueType=bugg`.

### 2026-12-27 correction

The first pass *added* the canonical tag without removing the folded synonym,
so 12 open items carried both forms, and two later-filed open items had no
`issue type`. The 2026-12-27 correction (SA-0MX61W3W4001DAKF, re-audit after
the parent audit rejected the backfill) removed the synonyms from 11 open
items and assigned `task` to the two missing-type items; a fresh export then
showed zero open items with an empty/invalid `issue type` or a synonym tag.
The refactor producer's filing path (`skill/refactor/workitem_creation.py`)
now passes `--issue-type task` on every `wl create` and uses only the
canonical `Refactor` tag (fix delivered under SA-0MY691CB3008M19O), so new
filings no longer re-open the metadata gaps.
