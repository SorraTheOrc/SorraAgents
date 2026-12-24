# Audit invalidation by documentation-only commits (spike findings)

**Work item:** `SA-0MXN5RGU0005KLRF` (gating spike for `SA-0MXKAJC83003ZUAT`,
"Ship: per-item documentation validation and release-wide doc review before
the dev-to-main merge").

## Conclusion

A **documentation-only commit after an audit does not invalidate that audit.**
The ship release gates therefore do not need a re-audit wave when the
documentation review commits on `dev` after gating checks 1-6. The measured
re-audit cost on the (unnecessary) forced path is recorded in the work-item
comments as an accepted cost, never as invalidation.

## Why — the audit freshness model

The audit freshness gate is **content-based and item-data-only**. Schema 3
hashes only the work item's own data — title, description hash, and AC rows in
`position` order (`{id, position, text, status}`) — and performs **zero git
invocations**: no file content, no `HEAD`, no repository state enters the
fingerprint (`docs/dev/audit-skill-reference.md`, "Content-based gate").

Consequently, a commit that touches documentation files changes neither the
work item data nor the fingerprint. The four probes required by the parent
confirmed this in practice (commands and verbatim JSON output are recorded in
the `SA-0MXN5RGU0005KLRF` work-item comments):

1. **Fingerprint scope** — `audit_runner.py check-freshness` stays
   `{"fresh": true, "hasFingerprint": true, "reason": "content fingerprint
   unchanged"}` after a docs-only commit and after a comment is added, and
   turns `{"fresh": false, "reason": "content changed"}` after a work-item
   description edit (the boundary the design relies on).
2. **Release gates** — `check-audit-gate.js` and
   `check-final-validation.js` contain no `HEAD`/`git`/commit-attestation
   coupling; read-only gate runs against a tree with a docs-only commit after
   the audit pass for a passing, content-fresh item.
3. **Forced re-audit cost** — a forced re-audit (`audit_runner.py issue <id>
   --force`) at the new `HEAD` hits an F3 full-suite cache miss and executes
   the full suite through the test skill; this is an accepted cost of the
   manual escape hatch, not invalidation.
4. **Residual risk** — no ship gate, worklog query or post-release tail step
   pins the audited commit hash in a way a later docs commit would break.
