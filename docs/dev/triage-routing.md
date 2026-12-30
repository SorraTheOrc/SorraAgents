# Post-push triage routing: entry-level classification and attachment

A post-push full-suite verification refusal (`red` or `missing`) is classified
on the verification's **entries** by
`skill/implement/scripts/implement.py::_route_post_push_failure_to_triage`
(SA-0MWOTZ17K005RH8P, SA-0MX2HBO4E009UWGO, SA-0MY9C05O1005X92B).

## Entry-level routing wins over the aggregate

`_resolve_post_push_verification` aggregates per-command entries with **red
wins over missing**. A verification can therefore carry both a `red` entry (a
genuine failing command) and a `missing` entry (no valid full-suite cache entry
for that command). Routing classifies on the **entries**, never on the
aggregate alone:

| Verification entries | Category | Outcome |
|---|---|---|
| any `red` entry | `test_failure` | triage helper (`skill/triage/scripts/check_or_create.py`) files/enhances a critical `[test-failure] <red test> — failing test` item, tag `test-failure`, priority `critical` |
| no `red` entry (aggregate `missing`, or mixed without red) | cache-miss gate artefact | **no worklog item**: one JSON line in `.worklog/logs/gate-artefacts.jsonl` plus a comment on the reporting work item (SA-0MY9C05O1005X92B) |

For a genuinely **mixed** verification the failure signature and title name the
`red` entry (the actionable one); the cache-gap entries are forwarded as
`supporting_evidence` and rendered under `## Supporting Evidence` only — never
as the signature.

The cache-miss refusal is fail-closed and self-remediating (run the full suite
for the pushed tree, then re-run `finish`); filing it as a work item produced
never-closing `[gate-artefact]` clutter that outlived releases. The ledger keeps
recurrences countable for the root-cause items (`SA-0MVXUCGPK003G2KV`,
`SA-0MVCTZRZD004CE3L`, `SA-0MXT66PDA001PCFU`).

## Attachment

- A `test_failure` (`red`) is a blocking child (`--parent <reporting-id>`, or
  `wl dep add <reporting-id> <issue-id>` when an existing matching item is
  enhanced).
- No cache-miss gate artefact is filed, so nothing is attached for it.

## Dedupe

The candidate scan unions the `test-failure` and legacy `gate-artefact` tags
across every priority, so a recurrence of the same signature enhances an
existing `test-failure` item instead of filing a duplicate. A
`category: gate_artefact` request to `check_or_create.py` is rejected and
creates nothing.
