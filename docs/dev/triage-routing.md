# Post-push triage routing: entry-level classification and attachment

A post-push full-suite verification refusal (`red` or `missing`) is routed to
triage through `skill/triage/scripts/check_or_create.py`. Two rules govern what
gets filed (SA-0MWOTZ17K005RH8P, SA-0MX2HBO4E009UWGO).

## Entry-level routing wins over the aggregate

`_resolve_post_push_verification` aggregates per-command entries with **red
wins over missing**. A verification can therefore carry both a `red` entry (a
genuine failing command) and a `missing` entry (no valid full-suite cache entry
for that command). `_route_post_push_failure_to_triage` classifies on the
**entries**, never on the aggregate alone:

| Verification entries | Category | Item |
|---|---|---|
| any `red` entry | `test_failure` | `[test-failure] <red test> — failing test`, tag `test-failure`, priority `critical` |
| no `red` entry (aggregate `missing`, or mixed without red) | `gate_artefact` | `[gate-artefact] <signature>`, tag `gate-artefact`, priority `high` |

For a genuinely **mixed** verification the failure signature and title name the
`red` entry (the actionable one); the cache-gap entries are forwarded as
`supporting_evidence` and rendered under `## Supporting Evidence` only — never
as the signature.

A cache-gap item's acceptance criteria are agent-satisfiable (restore the
full-suite cache entry for the pushed tree and re-run `finish`); no AC names a
test that does not exist.

## Attachment

- A `gate_artefact` item is attached `discovered-from: <reporting-id>` in its
  description — **never** as a blocking child (`--parent`) of the implementing
  feature item. A blocking child of a feature child surfaces to `phase_parent`
  as an epic grandchild and is offered to the driver as the next slice; the
  helper converts any supplied `parent_work_item_id` into a discovered-from
  link for that category.
- A genuine `test_failure` (`red`) keeps the existing behaviour: it is a
  blocking child (`--parent <reporting-id>`, or `wl dep add <reporting-id>
  <issue-id>` when an existing matching item is enhanced).

## Dedupe

The candidate scan unions the `test-failure` and `gate-artefact` tags across
every priority and matches both categories, so a recurrence of the same
signature enhances the existing item instead of filing a duplicate.
