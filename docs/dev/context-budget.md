# Context Budget — pi session startup static context

This document records the **pre-change baseline** for the pi session startup
static-context surface (measured at F1 implementation time, 2026-08-09), and
documents how to re-measure it. The reduction target is tracked by the epic
[SA-0MSJI53RX006E2PS — Reduce initial LLM context from skills and
skill-related startup files](https://github.com/SorraTheOrc/SorraAgents).

## Static vs dynamic context: two complementary budgets

This document — together with the committed
`docs/dev/context-budget.thresholds.json` and the pre-push gate that enforces
it — measures the **static startup** surface only: `AGENTS_GLOBAL.md`, the
project `AGENTS.md`, the skills description prose and
`skill/implement/SKILL.md`. It says nothing about what a session *adds* while
it works.

That runtime growth is a **second, separate budget**: the bytes a session
accumulates from tool results — whole-file reads, unbounded searches, `cat`
over generated artefacts. Measured on one live `implement` session (AI_Hell
`AH-0MWH4F375000X08G`, 2026-11-16), tool results were **409 KB — 83% of the
session context** after 8 min 34 s, against **51 KB — 10%** for the static
startup surface.

Canonical guidance for that **dynamic runtime** surface is
[`skill/shared/tool-output-budget.md`](../../skill/shared/tool-output-budget.md):
`jq` projections instead of `cat` over a generated artefact, capped `rg`
searches (`-m`, `-c`, `-l` before widening), and `read` with
`offset`/`limit` around a symbol a `rg -n` has already located.

They are **complementary, not substitutes** — neither replaces the other. This
document and its gate bound what a session *starts* with; the shared guidance
bounds what *each tool call adds*. Auditing session logs for tool-output waste
(and auto-filing improvement items from it) is deliberately out of scope here
and tracked separately under `SA-0MWJWJ1HV000EBKP`.

## Measurement tool

Canonical tool: `skill/context-audit/scripts/measure_context.py`.

```bash
# Human-readable table
python3 skill/context-audit/scripts/measure_context.py

# Machine-readable (JSON)
python3 skill/context-audit/scripts/measure_context.py --json

# Regression gate (exits 2 when any threshold is exceeded)
python3 skill/context-audit/scripts/measure_context.py --thresholds docs/dev/context-budget.thresholds.json
```

It reports bytes and a rough token estimate (`chars/4`) per component:

- `global_agents` — `AGENTS_GLOBAL.md` at repo root
- `project_agents` — project `AGENTS.md` at repo root
- `skills_prose` — sum of frontmatter `description` prose across
  `skill/*/SKILL.md` (the skills-discovery section of the session prompt)
- `total` — sum of the above

## Baseline (pre-change, 2026-08-09)

| Component | Bytes | Tokens (est.) | Loaded |
|---|---|---|---|
| Global AGENTS.md (`AGENTS_GLOBAL.md`) | 19,518 | ~4,880 | startup, every session |
| Project AGENTS.md (`AGENTS.md`) | 1,334 | ~334 | startup, this repo |
| Skills-section description prose (17 skills) | 3,523 | ~881 | startup, every session |
| **Total** | **24,375** | **~6,094** | startup |

Measured with the canonical tool:

```
Startup static-context budget (bytes / tokens):
  global_agents   :  19518 B /  4880 tok
  project_agents  :   1334 B /   334 tok
  skills_prose    :   3523 B /   881 tok (17 skills)
  total           :  24375 B /  6094 tok
```

> The full on-demand `SKILL.md` contents (172,905 B across 17 files, ~43K
> tokens) are **not** part of the startup surface — they load only when a
> skill is invoked — and are therefore excluded from this budget (they are
> addressed separately by F5, which trims them for on-demand cost).

> **F2 update (2026-08-09):** after compacting all 17 skill descriptions
> (SA-0MSLK78W7009HIXC), skills prose dropped from 3,523 B to **1,796 B**
> (~49% cut). New measured budget:
>
> ```
>   global_agents   :  19518 B /  4880 tok
>   project_agents  :   1334 B /   334 tok
>   skills_prose    :   1796 B /   449 tok (17 skills)
>   total           :  22648 B /  5662 tok
> ```
>
> Update `context-budget.thresholds.json` to the post-F2 values when F2 is
> accepted (the gate should pin the approved budget, not the pre-change one).

> **F4 update (2026-08-09):** after compacting `AGENTS_GLOBAL.md` to the
> ≤8,192 B budget (SA-0MSLK7LGA003J0KP), the global-file contribution
> dropped from 19,518 B to **8,170 B** (~58% cut). New measured budget:
>
> ```
>   global_agents   :   8170 B /  2042 tok
>   project_agents  :   1334 B /   334 tok
>   skills_prose    :   1796 B /   449 tok (17 skills)
>   total           :  11300 B /  2825 tok
> ```
>
> `context-budget.thresholds.json` now pins `global_agents: 8192` (the F4
> budget) with `total: 13049`.

> **F5 update (2026-08-09):** after trimming the six largest SKILL.md files
> (SA-0MSLK7SAE0032V9K), the **on-demand** skill-load surface dropped
> substantially (implementation-reference detail relocated to
> `docs/dev/*-skill-reference.md`, loaded only on demand):
>
> | Skill | Before (B) | After (B) | Reduction |
> |---|---|---|---|
> | audit | 52,116 | 11,991 | ~77% |
> | plan | 23,602 | 16,589 | ~30% |
> | implement | 21,911 | 15,447 | ~30% |
> | intake | 17,541 | 12,213 | ~30% |
> | ship | 12,306 | 8,672 | ~30% |
> | test | 8,322 | 6,007 | ~28% |
> | **Total** | **135,798** | **70,919** | **~48%** |
>
> The six heaviest skills now load with ≥28–77% less context per invocation,
> with all relocated detail preserved verbatim (or summarized with link + SA
> reference) in `docs/dev/`. Skill-doc tests were updated to check the
> reference docs (F5 AC4). The audit skill's `--no-context-files --no-skills`
> invariant is unchanged (enforced by `skill/audit/tests`).

> **Intake measurement note:** the intake baseline (3,492 B prose) was
> measured with a looser methodology that varied between sessions (3,371 B
> → 3,505 B depending on block-style YAML handling). This tool defines the
> canonical, deterministic measurement; subsequent features (F2–F6) and the
> final verification gate use it exclusively.

> **Assignee-release update (2026-11-03, SA-0MW0F91KN004J06U; widened
> 2026-11-08, SA-0MW7QTAHW0030FGV):** the canonical
> [Assignee release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)
> section states that **every non-empty assignee** is released on a terminal
> outcome and names the session backstop and the TTL-bounded stale-claim
> reaper. That added 880 B to `AGENTS_GLOBAL.md` (14,346 B →
> 15,226 B; total 19,970 B → 20,850 B); the committed thresholds below pin the
> new approved budget.

## Thresholds / regression gate

`docs/dev/context-budget.thresholds.json` ships the committed regression gate
(the approved startup budget, including the hygiene guidance added in
SA-0MT4DFE8Y004J8SP):

```json
{
  "global_agents": 18039,
  "project_agents": 4271,
  "skills_prose": 2580,
  "skill_implement_md": 15064,
  "total": 24801
}
```

> **Driven-child confinement brief note (2026-12-11, SA-0MX0G26S4001V4VR):** the
> implement brief now states that `IMPLEMENT_WORKTREE_PATH` is **enforced** by a
> single `implement.py` chokepoint ahead of every phase (plus the
> `confinement-check` JSON policy query), because the variable was previously
> written but never read — a driven child that strayed to the shared checkout
> was only caught after its session ended. That added 903 B
> (`skill_implement_md` `14161` → `15064`, a component excluded from `total`);
> the depth lives in
> [`docs/dev/implement-skill-reference.md`](implement-skill-reference.md#driven-child-confinement-enforcement-implement_worktree_path-sa-0mx0g26s4001v4vr).
> Conscious, recorded revision — the ratchet stays.

> **Submodule re-sync brief note (2026-12-10, RISE-0MX62RNN4006XX1M):** the
> implement brief now states that a created *and* resumed worktree re-syncs its
> submodule checkouts to the gitlinks `HEAD` records (and again after the
> finish recovery rebase), because a rebase rewrites the superproject tree but
> never a submodule working tree — the false full-suite red that followed was
> hand-diagnosed and hand-repaired. That added 675 B (`skill_implement_md`
> `13486` → `14161`, a component excluded from `total`); the depth lives in
> [`docs/dev/implement-skill-reference.md`](implement-skill-reference.md#worktree-submodule-re-sync-rise-0mx62rnn4006xx1m).
> Conscious, recorded revision — the ratchet stays.

> **startOn hold policy (2026-12-08, SA-0MWW2NW5A000LO4E):** the mandatory
> [`startOn` policy](../../AGENTS_GLOBAL.md#starton-real-time-based-dependencies-only)
> section (definition, dispatch exclusion, legitimate uses, anti-patterns,
> clearing obligation) added 1,648 B to `AGENTS_GLOBAL.md`
> (`global_agents 16391` → `18039`; `total 23242` → `24801`), and the
> implement brief's cross-reference added 263 B (`skill_implement_md 13223` →
> `13486`). Both are mandatory always-read brief content for a rule whose
> absence already hid a live item for ~6 months, so the thresholds were
> regenerated to the accepted surface after moving the RCA depth to
> `docs/dev/assignee-release.md`. `project_agents` and `skills_prose` are
> unchanged. Conscious, recorded revision — the ratchet stays.

> **Dispatcher claim family bump (2026-12-14, SA-0MXNBZ02M007VUDG /
> WL-0MXL332W9005IV3T):** the "Assignee release invariant" claim paragraph
> now names the whole dispatcher-claim family — the skill-derived
> `Audit (D)` / `Implement (D)` / `Plan (D)` / `Intake (D)` / `Risk-effort (D)`
> values plus the legacy `dispatcher` literal — adding 297 B to
> `AGENTS_GLOBAL.md` (`global_agents 18039` → `18336`; `total 24801` →
> `25098`); `project_agents` and `skills_prose` are unchanged. The family is
> one closed predicate shared with the TypeScript `isDispatcherAssignee`, so
> it is mandatory always-read content; the thresholds were regenerated to the
> accepted surface. Conscious, recorded revision — the ratchet stays.

> **Work-item ownership rule bump (2026-12-27, SA-0MXBZU1OA0088P8X):** the
> work-item repository ownership rule in `AGENTS_GLOBAL.md` (created in the
> repository whose code its acceptance criteria will change; foreign
> discovered items carry `discovered-from:<origin-id>`) added 787 B
> (`global_agents 18336` → `19123`; `total 25188` → `25954`;
> `project_agents`, `skills_prose` and `skill_implement_md` unchanged). The
> rule prevents misfiled work items and producer toil across every framework
> project, so the thresholds were regenerated to the accepted surface rather
> than compacting the rule. Conscious, recorded revision — the ratchet stays.

> **doc-review skill description note (2026-12-19, SA-0MXKA2863000NP9S):**
> the new `doc-review` skill adds its 90 B frontmatter description to the
> startup surface (`skills_prose 2580` → `2670`; `total 25098` → `25188`;
> `global_agents`, `project_agents` and `skill_implement_md` unchanged).
> The addition is deliberate — the skill is required by the release
> documentation gate — so the thresholds were regenerated to the new
> measured surface. Conscious, recorded revision — the ratchet stays.

### Implement SKILL.md body gate (SA-0MVYDCUWA001Z8K0)

The implement skill's `SKILL.md` is inlined verbatim into **every**
`/skill:implement` invocation, so its byte size is a per-turn cost separate
from the startup surface above. It regrew ~5× after the F5 trim (15,447 B
budget → 99,749 B by 2026-11-07), so it now has its own measured component
and threshold: `skill_implement_md: 13223` (AC1/AC4; the 23,829 B body was
reduced by the 2026-12 size reduction — see the revision note below). The
component is reported by `measure_context.py`
and is **excluded from `total`** — it is not startup context, and the
pre-push hook enforces it alongside the startup thresholds.

> **No-op finish contract (2026-11-09, SA-0MW74IL6B001AMQN):** the brief had
> only 57 B of headroom under the 20,000 B cap, so documenting the mandatory
> no-op finish / `--verification-only` contract could not fit. Rather than
> delete prose that the doc-consistency tests pin (the Step 5 worktree
> requirement, the removal-ownership rule, the rebuild note), the cap was
> revised to **22,000 B** — the body is now 21,576 B, still ~78% below the
> 99,749 B it started from. The ratchet stays: any further increase is a
> conscious, recorded budget revision.
>
> **Report AC-semantics note (2026-11-13, SA-0MUUI6ZCX001RO8V):** every
> report-rendering skill must now carry a mandatory note distinguishing the
> **skill session's** own acceptance criteria from the **work item's feature
> ACs** (work-item ACs live in the report's Use Cases section). The note adds
> ~256 B to the implement brief, which sat only 7 B under the 22,000 B cap,
> so the cap was revised to **22,500 B** (body 22,249 B). The same conscious
> revision rule applies: this is recorded, not a silent regrowth.
>
> **Finish-push narrative (2026-11-28, SA-0MWMRHW01009Q22Q):** the brief must
> state that a lost dev-push race **rebuilds the rebased worktree before the
> retry push** and that a rebuild failure **fails closed** (an unbuilt tree is
> never gated). The body had no headroom under the 22,500 B cap, so the cap
> was revised to **23,150 B** and the committed `skill_implement_md` threshold
> to **23,076 B** (the measured body). Detail stays in
> `docs/dev/implement-skill-reference.md`; the brief carries only the rule.
>
> **Table-backed AC read contract (2026-11-29, SA-0MWY746QB002OXI2):** Step 4
> must read acceptance criteria from the worklog `acceptance_criteria` table
> (`wl ac show <id> --json`), state the documented prose fallback for
> un-migrated stores (`wl doctor upgrade` absent / empty table) and the
> advisory-status caveat — all mandatory brief content an agent reads while
> implementing. The body grew to **23,829 B**, so the committed
> `skill_implement_md` threshold was revised to **23,840 B** and the
> `SKILL_IMPLEMENT_MD_CAP` to **23,950 B**. Conscious, recorded revision.
>
> **Size reduction (2026-12, SA-0MWY541XK002SV8V):** the brief was condensed
> from **23,719 B to 13,223 B** (−44.2 %; target < 13 KB met) with no
> functional instruction removed: every gate, rule, flag and doc-test-pinned
> phrase stays in the brief, and the pre-condensation body is archived
> verbatim in the
> [implement reference](implement-skill-reference.md#appendix--pre-condensation-implement-brief-sa-0mwy541xk002sv8v).
> The committed `skill_implement_md` threshold ratchets down to **13,223 B**
> (the measured body). `SKILL_IMPLEMENT_MD_CAP` stays 23,950 B as the outer
> ceiling; a future increase above the measured body is a conscious, recorded
> budget revision.
>
> **Auto-implement blockers brief note (2026-12-16, SA-0MX0JBRKG007ZJ8Z /
> SA-0MX28JSPV000BH05):** the implement brief now states the auto-implement
> blockers contract — the recursion rule (depth-first, deterministic, bounded,
> cycle-safe), the eligibility gate, the machine-readable vocabulary
> (`auto_implemented` / `blocked_auto_implement` / `cycle_detected` /
> `resumed_item`) and the `IMPLEMENT_NO_AUTO_BLOCKERS` opt-out — because it is
> mandatory always-read content an agent needs when an effort is blocked. That
> added 1,501 B (`skill_implement_md` `15620` → `17121`, a component excluded
> from `total`); the depth lives in
> [`docs/dev/implement-skill-reference.md`](implement-skill-reference.md#auto-implementing-blocking-work-items-sa-0mx0jbrkg007zj8z).
> Conscious, recorded revision — the ratchet stays.

> **Batching rule and reference map brief note (2026-12-18,
> SA-0MXP8K3O80070YAN):** the implement brief now states the concrete
> batching rule (one `bash` call for independent probes, no per-file `read`
> when one command answers, one `wl --json` call per question) and a
> reference map naming the exact `docs/dev/implement-skill-reference.md`
> section to open per trigger — so a leaf run stops opening the whole
> 7,000-line reference — plus the Step 9 background-launch/`wait_for_job`
> rule that removes the dominant finish-relaunch cause (77% of the 1.7×
> retry rate). That added 3,096 B (`skill_implement_md` `17353` → `20449`, a
> component excluded from `total`); the depth lives in
> [`docs/dev/implement-skill-reference.md`](implement-skill-reference.md#agent-round-trips-and-skill-read-overhead-sa-0mxp8k3o80070yan).
> Conscious, recorded revision — the ratchet stays.

> **Cross-repo code-root pointer brief note (2026-12-21,
> WL-0MXN5KWQG001V7YB):** the implement brief now carries a short pointer for
> cross-repo items (`## Code Root`) to the worktree-isolation page and the
> reference; the declaration, precedence, refusal verdict and remedy live in
> those documents. That added 441 B (`skill_implement_md` `20449` → `20890`, a
> component excluded from `total`); the depth lives in
> [`docs/dev/implement-skill-reference.md`](implement-skill-reference.md#cross-repo-delivery-checkout-and-code-root-resolution).
> Conscious, recorded revision — the ratchet stays.

> **Creation-site ownership guidance brief note (2026-12-27,
> SA-0MXBZU32J007FMOA):** the implement brief's discovered-work bullet now
> requires ownership resolution before creating an item (rule, `discovered-from`,
> helper link and `--parent` inheritance); the procedure stays in
> [`docs/dev/work-item-ownership.md`](work-item-ownership.md). That added 268 B
> (`skill_implement_md` `20890` → `21158`, a component excluded from `total`).
> Conscious, recorded revision — the ratchet stays.

**Before/after composition of a cold implement turn** (chars/4 token
estimate):

| Component | Before (2026-11-07) | After | Notes |
|---|---|---|---|
| `skill/implement/SKILL.md` body | 99,749 B / ~24,937 tok | **13,223 B / ~3,306 tok** | ≥86% cut from 99,749 B; 13,223 B gate (AC1, revised by SA-0MW74IL6B001AMQN, SA-0MUUI6ZCX001RO8V and SA-0MWY541XK002SV8V) |
| System prompt (AGENTS_GLOBAL + project AGENTS + skills prose) | ~21,080 B / ~5,270 tok | ~21,274 B / ~5,318 tok | unchanged by this item |
| **Cold implement turn (body + system)** | **~30,200 tok** | **~8,650 tok** | the intake-measured P50 was ~24–25k before further growth |

The deep reference prose was relocated **verbatim** to
`docs/dev/implement-skill-reference.md` (appendix "relocated SKILL.md prose"),
so no behavioural content is lost (AC2); the brief keeps the operational step
sequence and every command/flag an operator needs (AC3). Re-measure with:

```bash
python3 skill/context-audit/scripts/measure_context.py --json
```

> **Assignee-release invariant section (2026-11-02, SA-0MVVF7CZ6002UDKU):**
> the canonical **Assignee release invariant** section (plus the claim-step
> link) added ~1,170 B to `AGENTS_GLOBAL.md` (`global_agents 13016` →
> `14186`; `total 18640` → `19810`; `project_agents` and `skills_prose`
> unchanged). The addition is the single canonical statement of the
> release-by-default invariant that every skill doc now cross-references, so
> the thresholds were regenerated to the accepted surface rather than
> compacting the rule.

> **Recovery section (CG-0MUFIBB2X008A136 / SA-0MUN83EAF000G903):**
> thresholds raised to accommodate the "Recovering from a wiped/corrupt
> worklog database" section added to `AGENTS_GLOBAL.md` (see below).

> **Scope — what counts:** thresholds are measured with
> `measure_context.py --include-hidden` (all 16 skills, including the 5 hidden
> helpers that the pre-push gate audits). The visible-skills surface is
> smaller (1,168 B prose, 11,226 B total excluding hidden helpers).
> **Historical baseline (F1):** the pre-change table above (`24,375 B` total)
> is preserved for reference; the committed gate has always tracked the
> accepted budget, not that baseline — see F2/F4/F6 updates.

Use it in CI as:

```bash
python3 skill/context-audit/scripts/measure_context.py \
  --thresholds docs/dev/context-budget.thresholds.json || echo "context budget exceeded"
```

Exit codes: `0` within budget, `2` when a threshold is exceeded, `1` on
usage/measurement errors. `--threshold NAME=BYTES` overrides (repeatable)
and `--thresholds FILE` combine; inline `--threshold` wins for duplicate keys.

> **F6 verification (2026-08-09, SA-0MSLK7XNZ00366YY):** end-to-end
> verification of the context-reduction epic. Before/after measurements vs
> the F1 baseline (24,375 B total):
>
> | Component | F1 baseline (B) | After F2–F5 (B) | Reduction |
> |---|---|---|---|
> | global_agents | 19,518 | 8,144 | ~58% |
> | project_agents | 1,334 | 1,334 | — |
> | skills_prose | 3,523 | 1,796 | ~49% |
> | **total** | **24,375** | **11,274** | **~54%** |
>
> This is a **~54% reduction** in startup static context (~13.1 KB saved per
> session, well above the epic's ≥15% target). On-demand SKILL.md content also
> dropped ~48% (F5: 135,798 → 70,919 B across the six largest skills).
>
> **Post-F6 hygiene bump (2026-08-24, SA-0MT4DFE8Y004J8SP / SA-0MT7VTFIA000EFG6):**
> the stash-hygiene guidance added ~143 B to `AGENTS_GLOBAL.md` and ~389 B to
> `AGENTS.md`. Thresholds were bumped to the new measured surface
> (`global_agents 8335`, `project_agents 1723`, `skills_prose 1694` with
> `--include-hidden` / `1168` visible, `total 11752` / `11226` visible) so
> the gate remains green for the approved content. The measurement tool's
> default repo-root was also corrected (`parents[2]` → `parents[3]`) so the
> gate measures the repo root rather than the `skill/` directory.
>
> **Game/Gym scene parity section bump (2026-09-19, SA-0MU8HLU640065P42 /
> SA-0MU8QC3PI0047OWE):** the "Game Scenes and Gym Scenes Parity" section
> added ~816 B to `AGENTS.md` (`project_agents 2469` → `3285`; `total 13201` →
> `14017`; `global_agents` and `skills_prose` unchanged). Thresholds were
> regenerated to the new measured surface so the gate remains green for the
> approved content.
>
> **Session-per-child guidance bump (2026-09-26, SA-0MTLCCIPU0050Q52 /
> SA-0MUCMMYTV008QWI2):** the "Epic/parent items — one session per child"
> procedural guidance added ~1,336 B to `AGENTS_GLOBAL.md` (`global_agents
> 8884` → `10220`; `total 14137` → `15473`; `project_agents` and
> `skills_prose` unchanged). Thresholds were regenerated to the new measured
> surface so the gate remains green for the approved content.
>
> **Worklog recovery guidance bump (2026-09-29, CG-0MUFIBB2X008A136 /
> SA-0MUN83EAF000G903):** the "Recovering from a wiped/corrupt worklog
> database" safety section added ~833 B to `AGENTS_GLOBAL.md` (`global_agents
> 10220` → `11053`; `total 15473` → `16306`; `project_agents` and
> `skills_prose` unchanged). The addition was deliberate (critical recovery
> guidance applied to every project), so the thresholds were regenerated to the
> new measured surface with justification rather than compacting the safety
> text (SA-0MUN83EAF000G903 AC3).
>
> **Test execution policy bump (2026-10-14, SA-0MTYIMWQP0020ZUC / SA-0MV7TQOR4000RSFH):**
> the universal **Test execution policy** section (`## Test execution policy` —
> agents must never invoke test commands directly; every agent-initiated run
> goes through the test skill) added ~596 B to `AGENTS_GLOBAL.md`
> (`global_agents 11832` → `12428`; `total 17327` → `17923`; `project_agents`
> and `skills_prose` unchanged). The addition is deliberate policy applied to
> every project, so the thresholds were regenerated to the new measured
> surface with justification (AC2 of SA-0MTYIMWQP0020ZUC) rather than
> compacting the policy text.
>
> **Worktree-isolation guidance bump (2026-10-07, SA-0MUY9PSRS003V5CM):**
> strengthening the "MANDATORY — worktree requirement" in `AGENTS_GLOBAL.md`
> (stating that `cwd` is not sufficient, that a child/driven session must
> verify its worktree root before the first edit, and the worktree-safe
> `wl --worklog-dir <main-checkout>/.worklog …` invocation) added ~779 B
> (`global_agents 11053` → `11832`; `total 16427` → `17206`; `project_agents`
> and `skills_prose` unchanged). The addition is deliberate isolation-safety
> guidance applied to every project, so the thresholds were regenerated to the
> new measured surface with justification rather than dropping the guidance.
>
> **Global link-target bump (2026-11-02, SA-0MVZ4BECY002X81S):** making every
> file reference in `AGENTS_GLOBAL.md` absolute (so no link dangles for a
> reader of the installed `~/.pi/agent/AGENTS.md`, which has no `docs/` or
> `skill/` directory) added ~160 B (`global_agents 14186` → `14346`;
> `total 19810` → `19970`; `project_agents` and `skills_prose` unchanged).
> The growth is the absolute path prefix on five existing links, not new
> content; `tests/test_agents_global_links.py` now fails if a repository-relative
> link returns, so the thresholds were regenerated to the accepted surface
> rather than compacting normative wording.
>
> **Impact completion convention bump (2026-11-07, SA-0MW6EUWCF005W16Z):**
> the `## Impact` work-item completion convention added ~617 B to
> `AGENTS_GLOBAL.md` (`global_agents 15226` → `15843`) and ~590 B to
> `AGENTS.md` (`project_agents 3285` → `3875`; `skills_prose` unchanged;
> `total 20850` → `22057`). The addition is deliberate completion guidance —
> the standup report quotes each item's `## Impact` sentence — so the
> thresholds were regenerated to the new measured surface rather than
> compacting the convention.
>
> **Assignee-release invariant bump (2026-11-08, SA-0MW7QTAHW0030FGV):**
> clarifying that `needsProducerReview` is the only persistent hold and that
> the producer identity `Map` is released like any other claim added ~79 B to
> `AGENTS_GLOBAL.md` (`global_agents 15843` → `15922`; `total 22057` →
> `22136`; `project_agents` and `skills_prose` unchanged). The growth is the
> canonical-wording clarification (the retired producer-hold exception is
> removed), so the thresholds were regenerated to the new measured surface.
>
> **Driven-child placement-guard bump (2026-11-12, SA-0MW5FIJNQ002Z24I):**
> confining the "discover a blocker → start working on it" rule for driven
> sessions (a red first `finish` gate the child did not cause → triage →
> STOP, never `implement.py start` the new item) and naming another item's
> linked worktree as a forbidden write surface added ~346 B to
> `AGENTS_GLOBAL.md` (`global_agents 15922` → `16268`; `total 22136` →
> `22482`; `project_agents` and `skills_prose` unchanged). The growth is
> deliberate driven-session safety guidance (the incident child followed the
> blocker rule verbatim and wrote into a sibling worktree), so the thresholds
> were regenerated to the new measured surface rather than compacting the
> guidance. `skill_implement_md` stayed at its 22,000 B cap: the SKILL.md
> red-gate note was accommodated by trimming duplicated prose, not by raising
> the threshold. (The cap was later revised to 22,500 B by
> SA-0MUUI6ZCX001RO8V for the mandatory report AC-semantics note.)
>
> **Tool-output budget rollout bump (2026-11-17, SA-0MWJYHX6D008ZYE6 /
> SA-0MWJYIKGC004XHW5):** rolling the shared
> [tool-output budget](../../skill/shared/tool-output-budget.md) guidance out to
> the 20 skills, the four dev skill-reference docs and the global rule list
> added 232 B to `AGENTS_GLOBAL.md` (`global_agents 16159` → `16391`;
> `total 22769` → `23001`; `project_agents` and `skills_prose` unchanged). The
> growth is deliberate agent-efficiency guidance applied to every project, so
> the thresholds were regenerated to the new measured surface rather than
> compacting the rule. `skill_implement_md` moved 22343 → 22425 B, still under
> its 22,500 B cap.
>
> **Tool-output budget rollout verification (2026-11-17,
> SA-0MWJYIKGC004XHW5):** a fresh `measure_context.py --include-hidden`
> re-measurement matched the committed thresholds exactly — `global_agents
> 16391`, `project_agents 4271`, `skill_implement_md 22425`, `skills_prose
> 2339`, `total 23001` — so the revision above is current rather than stale.
> The rollout guard was then shown to fail when it should: deleting the
> `skill/audit/SKILL.md` reference line turned
> `TestSkillInventoryReferences::test_skill_md_references_shared_doc[audit]`
> red, and removing `skill/shared/tool-output-budget.md` turned
> `TestSharedDocExists::test_shared_doc_exists` plus the document-content class
> red. Both mutations were reverted. No `CONTEXT_BUDGET_SKIP=1` bypass was
> used at any point.
>
> **Stale-worktree debris note (2026-11-21, WL-0MWQLHDOS006CAIH):** documenting
> the placement guard's live-surface filter (and the hygiene script's prune
> remedy) in `skill/implement/SKILL.md` step 3 was accommodated **without**
> raising any threshold: the note was kept to four lines and ~350 B of
> duplicated prose was trimmed from the same file (the `StatusLifecycle`
> Integration bullets, the orphaned `Retry taxonomy` fragment and the
> belt-and-suspenders pointer, whose content lives in
> `implement-skill-reference.md`). `skill_implement_md` measures 22,405 B
> against the unchanged 22,425 B threshold, so the committed surface did not
> regress; no `CONTEXT_BUDGET_SKIP=1` bypass was used.
>
> ### Enforcement (committed gate)
>
> The regression gate is enforced in two places:
>
> 1. **Pre-push hook** (`.githooks/pre-push`): runs the gate on every push and
>    fails the push when a threshold is exceeded. Bypass with
>    `CONTEXT_BUDGET_SKIP=1` (not recommended). Fail-open when the tooling is
>    absent (e.g. worktrees of old commits).
> 2. **Tests**: `tests/test_context_budget_gate.py` asserts the gate passes
>    with the committed thresholds; `tests/test_pre_push_context_budget_gate.py`
>    drives the hook end-to-end with a simulated `dev` push and asserts that a
>    threshold exceed blocks the push. Both run on every test-suite execution,
>    so CI and pre-`in_review` runs fail on regression.
>
> **Subject of the gate:** the context-budget gate's subject is the pushed
> commit (`run_tests.py --gate-commit`). `implement.py finish` pushes from the
> **worktree** that holds the pushed commit (SA-0MVTFMB7K002Y1F3), so the gate
> materialises and measures the pushed files, not a stale main checkout;
> `finish` also fails closed (naming the commit, branch, worktree and actual
> `HEAD`) when the worktree cannot hold the pushed commit, and its
> `dev-push gate evidence` line records the resolved `root`/`head`/`pushed` and
> whether the full-suite entry was `cached`, `executed` or `no-evidence`.
> Because a linked worktree now shares the main checkout's cache namespace
> (SA-0MVEJIRZ60017H4V), the worktree's pre-push gate entries are written
> directly into the main checkout's `.worklog/cache` so post-push verification
> and the audit skill (F3) see them without the hook's `mirror_suite_cache`
> copy (which remains as a no-op safety net).
>
> The hook is only **active** when git dispatches to it. Two supported
> mechanisms satisfy this: (a) `core.hooksPath` points at `.githooks`
> (recommended; `install_pi.sh` sets this idempotently), or (b) the committed
> hook is installed into the active hooks directory (e.g.
> `.git/hooks/pre-push`). Verify with `git config core.hooksPath` and confirm
> the hook that git actually runs contains the context-budget gate. Repair the
> recommended wiring with `git config core.hooksPath .githooks`. A clone whose
> active hook is stale or missing the gate silently skips the check.
>
> Manual invocation:
>
> ```bash
> python3 skill/context-audit/scripts/measure_context.py \
>   --include-hidden --thresholds docs/dev/context-budget.thresholds.json
> ```
> Exit 0 = within budget, 2 = exceeded.

## Updating this baseline

After any intentional, reviewed context-surface change (e.g. F2–F5), re-run
the tool, update the table above, and update `context-budget.thresholds.json`
to the new values. The regression gate should always reflect the **accepted**
budget, so accidental regressions fail CI while approved reductions are
pinned in place.

## Rollout to all framework projects

The context-budget pre-push gate (F6, SA-0MSLK7XNZ00366YY) is enforced in
SorraAgents and every framework project: ContextHub, dev-scripts, llm-manager,
open_source_llm, Tableau-Card-Engine, and **AI_Hell**. (ampa was retired
2026-08-20 and is out of scope.) Each project ships the v2 pre-push hook
(`.githooks/pre-push`) with **worklog sync + context-budget gate + branch
policy**, wired via `core.hooksPath=.githooks` (or equivalent), plus its own
committed per-project thresholds file
(`docs/dev/context-budget.thresholds.json`).

> **AI_Hell rollout (SA-0MSN2ULOF007JJ35, 2026-10-14):** AI_Hell was the last
> in-scope project still on the v1 sync-only hook, with `core.hooksPath` unset
> and no thresholds file. It now ships the framework v2 hook (byte-identical to
> the ContextHub v2 hook), activates it with `core.hooksPath=.githooks`, and
> commits its own generated thresholds. Because AI_Hell has no repo-local
> `AGENTS_GLOBAL.md` or `skill/` tree, its measurement is `global_agents 0`,
> `project_agents 24044`, `skills_prose 0`, `total 24044`.

| Project | Hook | `core.hooksPath` | Thresholds file |
|---|---|---|---|
| SorraAgents | v4 (context-budget gate + sync + branch policy + full-suite gate) | `.git/hooks` | `docs/dev/context-budget.thresholds.json` |
| ContextHub | v2 | `.githooks` | `docs/dev/context-budget.thresholds.json` |
| dev-scripts | v2 | `.githooks` | `docs/dev/context-budget.thresholds.json` |
| llm-manager | v2 | `.githooks` | `docs/dev/context-budget.thresholds.json` |
| open_source_llm | v2 | `.githooks` | `docs/dev/context-budget.thresholds.json` |
| Tableau-Card-Engine | v2 | `.githooks` | `docs/dev/context-budget.thresholds.json` |
| AI_Hell | v2 | `.githooks` | `docs/dev/context-budget.thresholds.json` |

> **Measurement scope in non-SorraAgents projects.** `install_pi.sh` symlinks
> the global guidance to `~/.pi/agent/AGENTS.md` (machine-global), **not** into
> each repository. Consequently `measure_context.py` reports
> `global_agents = 0` and `skills_prose = 0` (no repo-local `skill/` tree) in
> the sibling projects: each project's gate protects its **repo-local**
> startup surface (chiefly its own `AGENTS.md`), while the machine-global
> surface is gated by SorraAgents itself. This is expected, not a wiring bug —
> the sibling thresholds files record `global_agents 0` and `skills_prose 0`.

### How the v2 gate works in a multi-project framework

The gate is identical across projects; what differs per project is the
**thresholds file** (each repo has its own `AGENTS.md`, `AGENTS_GLOBAL.md`, and
skill set, so the measured startup surface differs). The hook:

1. resolves `measure_context.py` from the **local** path
   (`skill/context-audit/scripts/measure_context.py`) when present
   (SorraAgents only), otherwise from the **global symlink**
   (`~/.pi/agent/skills/context-audit/scripts/measure_context.py`) installed
   by `install_pi.sh`;
2. reads the project's **committed** thresholds file
   (`docs/dev/context-budget.thresholds.json`);
3. runs `measure_context.py --include-hidden --thresholds <file>` and fails
   the push when any threshold is exceeded.

### Global fallback path for measure_context.py

Only SorraAgents ships `skill/context-audit/` in-repo. All other framework
projects get the skill via `install_pi.sh`, which symlinks the whole skills
tree to `~/.pi/agent/skills/`; the hook therefore falls back to
`~/.pi/agent/skills/context-audit/scripts/measure_context.py` when the local
path is absent. This keeps the gate working in any project whose machine has
run `scripts/install_pi.sh`, and stays **fail-open** when the framework is
entirely absent (old repos, fresh worktrees, machines without pi installed).

### Per-project threshold generation workflow

Each project's thresholds are generated from its own measurement (AC2,
SA-0MT1WO815009KXUC):

```bash
# from the project root, using the installed global skill:
python3 ~/.pi/agent/skills/context-audit/scripts/measure_context.py \
    --include-hidden --generate-thresholds

# or write the file directly (match the project docs layout):
python3 ~/.pi/agent/skills/context-audit/scripts/measure_context.py \
    --include-hidden --write-thresholds docs/dev/context-budget.thresholds.json
```

Commit the generated `docs/dev/context-budget.thresholds.json` with the hook
installation. Re-generate (and update the file) only when the project's
context surface changes intentionally.

### New projects via install_pi.sh

`scripts/install_pi.sh` (hook wiring, SA-0MT1WUEIT006U1HC;
SA-0MV8M4OVX000QHSM) automates the gate for **future** projects. When run
inside a git project, it installs the hook variant appropriate to that project:

- **Canonical source repo (SorraAgents)** — the repo ships the repo-local
  full-suite runner (`skill/test/scripts/run_tests.py`), so it receives the
  **v3** `.githooks/pre-push` (context-budget gate + worklog sync + branch
  policy + full-suite test gate).
- **Every other project** — no repo-local runner exists, so it receives the
  **framework v2** `.githooks/pre-push.v2` (context-budget gate + worklog sync
  + branch policy, **no** full-suite gate). The v3 full-suite gate hard-fails a
  `dev`/`main` push when `skill/test/scripts/run_tests.py` is absent, which
  would block every push in a freshly wired sibling project.

In both cases it:

1. copies the selected hook from the source SorraAgents checkout into the
   project's `.githooks/pre-push` (idempotent — only when absent);
2. sets `core.hooksPath=.githooks` if not already configured;
3. verifies the global context-audit skill symlink path
   (`~/.pi/agent/skills/context-audit/scripts/measure_context.py`);
4. reminds the operator to generate and commit a per-project thresholds
   file if one is missing.

Bypass hook installation with `PI_SKIP_HOOK_INSTALL=1`.

> **Note:** `install_pi.sh` only *creates* `.githooks/pre-push` when it is
> absent; it never overwrites an existing hook. A project that already ships an
> older (e.g. v1 sync-only) `.githooks/pre-push` therefore needs its hook
> replaced explicitly — as AI_Hell did in SA-0MSN2ULOF007JJ35. Likewise, a
> non-SorraAgents project that was wired with a v3 hook before
> SA-0MV8M4OVX000QHSM must replace `.githooks/pre-push` with the framework v2
> template (or set `TEST_SCOPE_SKIP=1`) manually.

### End-to-end verification (real project)

The gate is verified against the real AI_Hell checkout (SA-0MSN2ULOF007JJ35),
not a temporary test repo, by invoking the installed hook with a simulated
`dev` push on stdin:

```bash
cd /home/rgardler/projects/AI_Hell   # no local skill/context-audit → global symlink

# Within budget → push allowed (exit 0)
WORKLOG_SKIP_PRE_PUSH=1 sh .githooks/pre-push <<'EOF'
refs/heads/dev 0000000000000000000000000000000000000000 refs/heads/dev 1111111111111111111111111111111111111111
EOF

# Over budget → push blocked (exit 1). Temporarily point the committed
# thresholds at an impossible budget, then restore them.
printf '{"global_agents":0,"project_agents":1,"skills_prose":0,"total":1}\n' \
  > docs/dev/context-budget.thresholds.json
WORKLOG_SKIP_PRE_PUSH=1 sh .githooks/pre-push <<'EOF'
refs/heads/dev 0000000000000000000000000000000000000000 refs/heads/dev 1111111111111111111111111111111111111111
EOF
# → exit 1: "ERROR: Context budget exceeded committed thresholds."
```

The rollout push of AI_Hell's `dev` branch (`5b519480..bbf42c84`) then ran the
live v2 hook (branch policy + context-budget gate + worklog sync) and completed
successfully, confirming the gate is active for ordinary pushes.

### Troubleshooting

| Symptom | Cause / resolution |
|---|---|
| Gate never runs | `measure_context.py` unavailable locally and globally → hook is fail-open by design (old repos/worktrees/machines without pi). Run `scripts/install_pi.sh` to install the global skill. |
| Push blocked by context budget | Startup surface exceeded committed thresholds. Re-run `measure_context.py --include-hidden --thresholds docs/dev/context-budget.thresholds.json` to see which component regressed; fix the regression, or (only for intentional, reviewed changes) regenerate thresholds per the workflow above. |
| Need to bypass the gate | `CONTEXT_BUDGET_SKIP=1` bypasses the context-budget gate universally (not recommended; never use to ship a regression). |
| Worklog sync not running | `WORKLOG_SKIP_PRE_PUSH=1` disables worklog sync (must not be set globally); `wl`/`worklog` binary missing also skips sync (pushing continues). |
| Branch policy wrongly blocking | `BRANCH_POLICY_SKIP=1` bypasses the protected-branch check (not recommended). |
| Hook not executing | Verify `git config core.hooksPath` returns `.githooks` in the project; ensure `.githooks/pre-push` is executable (`chmod +x`). |
