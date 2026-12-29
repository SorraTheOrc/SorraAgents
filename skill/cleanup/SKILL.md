---
name: cleanup
description: "Clean up completed work: prune merged branches and report. Use when asked: 'clean up', 'prune branches'."
---

# Cleanup Skill

Triggers: "clean up", "tidy up", "cleanup", "housekeeping".

## Purpose

Inspect repository branches, identify merged or stale work, remove safely
deletable branches, and produce a concise report of actions and next steps.

## Required tools

- `git` (required) and `gh` (GitHub CLI) — the latter optional, for PR summaries.
- Deterministic scripts under `$(skill_path cleanup)/scripts/` implement the
  non-interactive steps below. Each supports `--dry-run`, `--yes`,
  `--report <path>`, `--quiet`, and `--verbose`.

## Policy

- **Prefer canonical scripts** (`inspect_current_branch.py`,
  `switch_to_default_and_update.py`, `summarize_branches.py`,
  `prune_local_branches.py`, `delete_remote_branches.py`) over ad-hoc git.
  Fall back to manual git only in edge cases and only on explicit instruction.
- **Refuse** to run scripts when risky conditions exist (uncommitted/modified
  scripts) without confirmation.
- **Offer audit skill** as an option when presenting choices to the user.

## Preconditions & safety

- Never rewrite history or force-push without explicit permission.
- Protected branches: `dev`, `main`, `master`, `develop` — never target for deletion
  (enforced by `PROTECTED_BRANCHES` in `prune_local_branches.py` and the `protected`
  flag in `summarize_branches.py`; the currently checked-out branch is never pruned).

## Steps

### 0. Work-item audit gate

Before any branch operations, determine whether the current branch is associated with a work item and, if so, verify its acceptance criteria are met via the audit skill. This gate applies to interactive skill invocations; scheduled non-interactive runs of the cleanup scripts are unaffected.

1. **Inspect the current branch.** Run `$(skill_path cleanup)/scripts/inspect_current_branch.py --report /tmp/cleanup/inspect_current.json` (the same script used in Step 1) and read the `work_item_id` field from the JSON report.

   - **No `work_item_id`** (e.g. on `main` or a branch without a work-item token) → skip this step and proceed to Step 1.
   - **`work_item_id` present** → continue below.

2. **Invoke the audit skill.** Reuse the existing audit skill — `/skill:audit <work-item-id>` or `python3 $(skill_path audit)/scripts/audit_runner.py issue <work-item-id>` (see `../audit/SKILL.md`); do not implement audit logic here. For long audits, follow its Monitored Run Execution contract.

3. **Apply the decision rule.** Read the audit report's `Ready to close:` verdict and its `## Acceptance Criteria Status` table (or `No acceptance criteria defined.` when none exist):

   - **`Ready to close: Yes`** (every criterion `met` or `adjusted`) → the work is verified complete:
     1. Transition the work item: `wl update <work-item-id> --status completed --stage in_review --assignee "" --json` (the `--assignee ""` releases the item's scheduling hold — see the [assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant))
     2. Add a comment: `wl comment add <work-item-id> --comment "Cleanup audit passed on branch <branch-name>. Work item transitioned to in_review." --author <agent-name> --json`
     3. Proceed to Step 1.
   - **Any criterion `unmet` or `partial`** → **abort cleanup**. List the failed criteria and verdicts; skip Steps 1-8 entirely and suggest fixing the unmet criteria and re-running.
   - **No acceptance criteria defined** → **abort cleanup**: completion cannot be verified. Suggest adding acceptance criteria and re-running.
   - **No parseable verdict / audit failure** → **abort cleanup** and follow the audit skill's failure handling.

### 1. Inspect current branch

Run `$(skill_path cleanup)/scripts/inspect_current_branch.py --report /tmp/cleanup/inspect_current.json` to detect the default branch, merge status, uncommitted changes, and unpushed commits.

Display the report to the user before any prompts. Include: branch name, default branch, merge status, uncommitted changes, unpushed commits count+summary, and report file path. If no uncommitted/unpushed changes, skip to step 3.

### 2. Handle uncommitted/unpushed changes

Present the inspection report and offer options (push, stash, skip, or audit-branch review). Do not proceed without approval. If unresolvable, pause and guide the user.

### 3. Switch to default and update

Run `$(skill_path cleanup)/scripts/switch_to_default_and_update.py --report /tmp/cleanup/switch_default.json` to fetch and fast-forward the default branch. If pull fails (conflicts), ask the user how to proceed — do not auto-resolve.

### 4. Summarize branches

Run `$(skill_path cleanup)/scripts/summarize_branches.py --report /tmp/cleanup/branches.json` to list local branches and open PRs targeting default. Present the report for deletion decisions. Branches merged with no open PRs are deletion candidates; branches with unmerged commits or open PRs need explicit authorization.

### 5. Delete local merged branches

Run `$(skill_path cleanup)/scripts/prune_local_branches.py --branches-file <file> --report /tmp/cleanup/prune_local.json` with an explicit branch list from the summarize report and user input. Never delete outside that list. Use `--dry-run` for preview. `dev`, `main`/`master`/`develop` and the currently checked-out branch are never pruned (`PROTECTED_BRANCHES`); `summarize_branches.py` and `delete_remote_branches.py` flag the same branches `protected` so they never reach a deletion list (SA-0MX9P7BTP005IHM6).

### 6. Delete remote merged branches

Run `$(skill_path cleanup)/scripts/delete_remote_branches.py --days 14 --report /tmp/cleanup/delete_remote.json` to delete remote branches merged into default and older than the threshold. Use `--dry-run` for preview.

### 7. Handle remaining branches

Offer interactive options for unmerged branches: rebase, merge, create PR, or assign to a work item. Provide guidance on next steps.

### 8. Clean up temp files and report

Remove temporary files. Produce a concise report: branches deleted (local + remote), kept (with reasons), and any skipped or manual-intervention items.

**Safety:** If default branch cannot be fast-forwarded, pause or abort.

**Output:** Human-readable summary.

## Worklog context

Fetch relevant work item context before cleanup decisions: `wl show <id> --json`.
Reference branches and actions in work item comments. Size every read per the
shared [tool-output budget](../shared/tool-output-budget.md) — one `wl show` per
item per session.


## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name cleanup --headline "<1-3 sentence headline summary>" --ac "Merged branches assessed | git branch --merged | met" --ac "Stale branches pruned | git branch -d | met" --ac "Orphaned stashes triaged (deleted only with permission) | git stash list | met" --ac "Cleanup report posted to work item | wl comment | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

