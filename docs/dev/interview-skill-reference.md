# Interview skill — implementation reference

Deep implementation-reference detail for the shared interview-conduct skill
(`$(skill_path interview)/SKILL.md`). This document preserves the full
reference for maintainers; agents consume the SKILL.md directly.

## Consuming skills

Both `$(skill_path intake)/SKILL.md` (§ Interview) and
`$(skill_path plan)/SKILL.md` (§ Interview)
reference this shared skill. Each consuming skill retains its own skill-specific
capture fields:

- **Intake** — seed context, what to capture per feature (user stories, ACs,
  constraints).
- **Plan** — target outcome, definition of done per feature (pass/fail checks),
  constraints (performance, compatibility, rollout), risky assumptions.

## Shared interview rules summary

| Rule | Location |
|------|----------|
| ≤ 3 high-signal questions per round | § 1 |
| Multiple-choice preferred, freeform allowed | § 2 |
| **Recommended:** `<option>` — `<rationale>` | § 3 |
| Producer-review handoff — genuine decisions only | § 4 |
| Idempotent appendix recording | § 5 |
| No invented requirements | § 6 |
| Respect `.gitignore` | § 7 |

## Code Root declaration (cross-repo items)

An item can be *tracked* in one repository's worklog and *delivered* in
another. The delivery repository is declared in the item description, never
inferred from prose, and this section is the **single statement** of the
convention — `$(skill_path intake)/SKILL.md` and `$(skill_path plan)/SKILL.md`
reference it rather than restating it.

**When it is asked.** The interview asks exactly one question — the delivery
checkout — and only when the item's Key Files cannot exist in the worklog
checkout (`key_files_outside_checkout`). An item with no Key Files section, or
whose Key Files all exist in the worklog checkout, is asked nothing and gains no
section. The question is the shared interview question with the recommended
option named, per § 2 and § 3 above.

```bash
# Verdict only — asks nothing and writes nothing when the item is in-repo
python3 $(skill_path intake)/scripts/intake.py code-root <work-item-id> \
  --worklog-checkout <path-to-worklog-checkout>

# Record the answer as the declaration
python3 $(skill_path intake)/scripts/intake.py code-root <work-item-id> \
  --path <absolute-delivery-checkout>
```

**The form.** A `## Code Root` section holding one absolute path, written at the
end of the description:

```markdown
## Code Root

/home/dev/delivering-repo
```

Re-running with the same answer writes nothing (no duplicate section); a
different answer rewrites the existing section in place.

**Carried forward and validated.** The plan skill restores the section when a
rewrite drops it and validates it before the item is marked `plan_complete`:

```bash
python3 $(skill_path plan)/plan_helpers.py carry-code-root <work-item-id> \
  --description-file <rewritten-description>
python3 $(skill_path plan)/plan_helpers.py code-root <work-item-id>
```

The gate reports `proceed` (no declaration — an in-repo item — or a valid
declaration) or `open_question` with a named reason (`relative_path`,
`path_not_found`, `not_a_git_root`, `empty_declaration`, `multiple_paths`). An
`open_question` becomes an Open Question; it is never a silent drop. A rewrite
that declares a *different* checkout is reported as `conflict` and left for the
planner rather than merged.

**One reader.** Extraction, normalisation, precedence and validation all live in
`shared/code_root.py` (`extract_code_root_from_description`,
`resolve_code_root`) with the writer/validator in
`shared/code_root_declaration.py`. No skill holds a parser of its own, so the
writer and the reader cannot disagree about the markdown form. Precedence for
consumers is unchanged: explicit flag > `IMPLEMENT_CODE_ROOT` > the declaration
> the worklog checkout.

## Producer review handoff

The handoff is a **persistent hold** and is used only for a **genuine producer
decision** (business rule, user-experience or product-strategy choice,
budget/priority trade-off, anything outward-facing or expensive to reverse).
Routine questions — answerable by repo research or a documented reasonable
assumption — are recorded in the Appendix and the run continues; they never set
the hold.

When a genuine handoff is required:

```bash
wl reviewed <work-item-id> true
```

Rationale and worked examples:
[routine-vs-producer-handoff.md](./routine-vs-producer-handoff.md).

The consuming skill documents the handoff policy:

- **Intake:** Agent **STOP** and wait for the producer's response.
- **Plan:** Handoff-only — release to `open` only when the session genuinely
  ends; if the run will resume in-session, hold `in_progress` or re-claim via
  `StatusLifecycle.ensure_claimed` immediately on resume.
