---
name: effort-and-risk
disable-model-invocation: true
description: "Estimate effort/risk via WBS, PERT, risk matrix for a planned work item. Use when estimating."
---

Purpose
-------

Produce a machine-readable engineering estimate (effort + risk) and human-readable summary for a prepared work item.

**Outputs**: JSON object with effort (units, t-shirt size, O/M/P, expected, recommended, range), risk (probability, impact, score, level, drivers, mitigations), confidence, assumptions, unknowns. Human summary posted by orchestrator.

## Status lifecycle

`run_skill.py` does **not** modify the work item's `status` or `stage`. The
pre-run status is captured and restored deterministically via the shared
`StatusLifecycle` helpers (`StatusLifecycle.show` / `StatusLifecycle.update_status`).
The context manager is deliberately **not** used here: its success exit sets
`status=completed`, which would violate the lifecycle — items at
`intake_complete`/`plan_complete` stay `open` until the post-release close.
**Invariant: actively worked => `in_progress`.** No `wl` mutation while
`status: open`; in-session resumers must `StatusLifecycle.ensure_claimed`
before mutating, or gate with `require_claimed`.

## Worklog resolution

`orchestrate_estimate.py` injects the resolved `--worklog-dir` into every `wl`
call (`wl show`, the effort/risk `wl update`, and `wl comment add`) via the
shared resolution in `../shared/status_lifecycle.py` (explicit flag →
prefix-to-sibling scan → cwd chain → `wl` cwd default), so the correct store
resolves regardless of invocation directory. See `docs/dev/worklog-sync.md`.

## Gating

Issue MUST be in `intake_complete` or `plan_complete` stage. If not, refuse with: "The issue does not have a sufficiently detailed plan... Run the intake skill with `/skill:intake <issue-id>` or the plan command with `/skill:plan <issue-id>`." No other output on refusal.

## When to use

After the Producer sets stage to `intake_complete` or `plan_complete`. Estimates can be applied early and refined later.

## Required inputs

- Issue ID (fetch with `wl show <id> --json`)
- WBS from child work items (or parent item itself for small scope)
- O/M/P estimates (overall, optionally per-item; scripts aggregate)
- Overheads: coordination, review, testing, risk buffer (listed separately)
- Risk: Probability (1–5) and Impact (1–5) for parent and each child, with short titles
- Certainty % (0–100)
- Assumptions and unknowns (short strings each)

## Principles

- Canonical unit: effort_units; E = (O + 4M + P) / 6 (PERT)
- Surface assumptions and unknowns explicitly
- T-shirt boundaries from `references/t-shirt_sizes.json`

## Workflow (from repo root)

1. Fetch issue: `wl show <issue-id> --json`
2. Prepare JSON input with items, O/M/P, overheads, risk, certainty, assumptions, unknowns
3. Run orchestrator, capture output to a **temp path outside the repository**:

   ```sh
   python3 $(skill_path effort-and-risk)/scripts/run_skill.py --issue <id> <<'JSON' > /tmp/effort-risk-final-<id>.json
   { "items": [...], "o": ..., "m": ..., "p": ..., "overheads": {...}, "parent": {...}, "children": [...], "certainty": 85, "assumptions": [...], "unknowns": [...] }
   JSON
   ```

   The script gates, computes, updates issue metadata, and posts a comment. Returns JSON with `human_text` and `comment_result`.

   > **Important:** Always redirect output to `/tmp/` — never to a repo-relative path. Transient artifacts in tracked directories dirty the working tree and block `implement.py start`.

4. Verify: `wl show <issue-id> --format full`

## Scripts

- Orchestrator: `$(skill_path effort-and-risk)/scripts/orchestrate_estimate.py`; CLI wrapper: `run_skill.py`; calculators: `calc_effort.py`, `calc_risk.py`, `calc_effort_with_risk.py`; formatters: `assemble_json.py`, `json_to_human.py`.
- Tool output: follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

### Policy

- **Prefer the orchestrator script** over ad-hoc commands; if it is missing/fails, request human guidance.

### Example

```sh
python3 $(skill_path effort-and-risk)/scripts/run_skill.py --issue <work-item-id> <<'JSON' > /tmp/effort-risk-final-<work-item-id>.json
{ ... }
JSON
wl show <work-item-id> --format full
```


## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name effort-and-risk --headline "<1-3 sentence headline summary>" --ac "PERT estimate computed — O/M/P and expected effort recorded | effort report | met" --ac "Risk score assessed — probability and impact rated | risk report | met" --ac "Confidence stated and work breakdown suggested | WBS table | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

