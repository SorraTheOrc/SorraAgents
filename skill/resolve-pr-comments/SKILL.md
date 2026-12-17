---
name: resolve-pr-comments
description: "Fetch GitHub PR review comments, propose fixes, resolve threads after approval. Use when handling PR comments."
license: MIT
compatibility: pi
metadata:
  audience: developers
  workflow: github
---

## What I do

- Fetch code review comments from a GitHub pull request and check out the PR branch
- Categorise each comment and present a detailed plan of proposed fixes (or disagreements) for approval
- After approval, implement fixes, commit, push, reply to threads, and resolve them
- For non-code comments (general PR comments, questions), propose responses in chat without taking action

## When to use me

Use this skill when a PR has review comments to address, you want to systematically resolve all feedback, or you need to reply to reviewers explaining what was fixed (or why you disagree).

## Required information

Provide one of: a **PR URL** (`https://github.com/owner/repo/pull/123`),
**PR number + repository** (`PR #123 in owner/repo`), or **PR number only**
(when already in the correct repository context).

---

## Workflow

### Phase 1: Discovery (Read-Only)

1. **Get PR metadata**: `gh pr view <PR_NUMBER> --repo <OWNER/REPO> --json headRefName,baseRefName,title,url`
2. **Fetch review comments**: `gh api repos/<OWNER>/<REPO>/pulls/<PR_NUMBER>/comments` — returns comments with `id`, `body`, `path`, `line`, `diff_hunk`, `user.login`.
3. **Fetch general PR comments**: `gh api repos/<OWNER>/<REPO>/issues/<PR_NUMBER>/comments`
4. **Checkout the PR branch**: `git fetch origin <branch_name> && git checkout <branch_name>`
5. **Read referenced code**: For each comment, read the file at the specified line.

### Phase 2: Analysis & Planning

Categorize each **code review comment** as: (1) **Actionable fix**, (2) **Suggestion to evaluate**, (3) **Question**, or (4) **Disagreement**. General PR comments are not actioned automatically — propose a response in chat.

Present a structured plan:

```
## PR Review Resolution Plan
**PR:** #<number> - <title> | **Branch:** <branch_name> | **Comments:** <X> code, <Y> general

### Code Review Comments
#### [<file>:<line>] by @<reviewer>
> <quoted comment>
**Category:** Actionable fix | **Action:** <description> | **Files:** <list>

### General PR Comments
#### by @<reviewer>
> <quoted comment> | **Proposed response:** <suggested reply>

**Summary:** <N> fixes, <N> disagreements, <N> questions, <N> general responses
**Ready to proceed?** Reply "yes" to implement, or provide feedback.
```

### Phase 3: Execution (After Approval)

Only proceed after user confirms the plan.

1. **Implement fixes**: Edit files for each approved actionable fix; track addressed comment IDs.
2. **Build, test, commit**: Follow build → test → commit order; never commit without passing tests. Build (`npm run build`, skip if no build script), then run the full suite via the [test skill](../test/SKILL.md) (`/skill:test` — run → triage → evaluate → loop until green). Never run `npm --silent test` directly (it bypasses the per-repo test cache). Only when green, stage, commit, and push, capturing the commit hash for replies:

   ```bash
   git add <files> \
     && git commit -m "Address PR review feedback\n\n- <summary of fix 1>\n- <summary of fix 2>" \
     && git push origin <branch_name>
   ```

3. **Reply to threads**:

   ```bash
   gh api repos/<OWNER>/<REPO>/pulls/<PR_NUMBER>/comments \
     -X POST -f body="<action or explanation>" -F in_reply_to=<COMMENT_ID>
   ```

   - Fixes: `Fixed in <hash>. <description>`
   - Disagreements: `Current implementation is correct because <reasoning>.`

4. **Resolve threads**: Fetch thread IDs via GraphQL, then resolve each:

   ```bash
   # Get thread IDs
   gh api graphql -f query='query { repository(owner:"<OWNER>", name:"<REPO>") { pullRequest(number: <N>) { reviewThreads(first:100) { nodes { id isResolved comments(first:1) { nodes { databaseId } } } } } } }'
   # Resolve each addressed thread
   gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: "<THREAD_ID>"}) { thread { isResolved } } }'
   ```

5. **Report completion**: Output a summary with commit hash, fixes applied, disagreements explained, threads resolved, and pending items.

## Guidelines

Never auto-execute (present the plan and wait for approval); respect and
explain disagreements clearly; group related fixes; reference commits in
replies; do not resolve questions (only threads where action was taken); verify
push access; notify the user if the branch is behind; and size reads/searches
per the shared [tool-output budget](../shared/tool-output-budget.md) (`jq` over
`cat`, ~10 KB per result).

## Error handling

- **Comment on outdated code**: Note in the plan; fix may need adjustment
- **Ambiguous requests**: Ask for clarification rather than guessing
- **Permission denied**: Report and suggest checking repository access
- **Branch not found**: Verify the PR is still open

## Scripts

This skill does not ship an orchestrator script. Use `gh` + local edit/build/test steps as documented above.



## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name resolve-pr-comments --headline "<1-3 sentence headline summary>" --ac "PR review comments fetched | gh pr view/comments | met" --ac "Fixes proposed and applied where approved | diffs | met" --ac "Threads resolved after approval | gh api resolve | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

