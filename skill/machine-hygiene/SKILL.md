---
name: machine-hygiene
description: "Evaluate machine performance pressure and propose safe, approved remediations. Use when checking host or machine hygiene."
---

# Machine-Hygiene Skill

## Purpose

Automates the manual performance-pressure analysis performed on hosts running
many concurrent pi agent sessions and test suites. It collects metrics,
analyses root causes, proposes concrete remediations, requires explicit
operator approval before any destructive action, executes the approved subset,
and reports before-and-after state.

**Read-only by default** — no process is killed, deleted, or modified without
explicit operator/producer approval.

> **Tool output:** follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## Triggers

- `/skill:machine-hygiene`
- "machine hygiene", "machine-hygiene", "check machine health"

## Usage

```bash
python3 $(skill_path machine-hygiene)/scripts/evaluate.py
```

When invoked via `/skill:machine-hygiene` from the Pi chat, the skill runs
the evaluate script and displays the output in the chat window.

## Workflow (6 steps)

### Step 1 — Diagnostic Evaluation (Before Table)

Collects and renders a **before table** with the following metrics, each
classified as **low** (green), **warning** (amber), or **critical** (red):

| Metric | Source | PSI line (basis) | Classification basis |
|---|---|---|---|
| Load average | `/proc/loadavg` vs. core count | — | Configurable multiplier |
| CPU pressure | `/proc/pressure/cpu` | `some` avg10 (% of time *any* task stalled on CPU) | Percentage thresholds (`cpu_pressure`) |
| Memory pressure | `/proc/pressure/memory` | `full` avg10 (% of time *all* tasks stalled on memory) | Percentage thresholds (`memory_pressure`) |
| I/O pressure | `/proc/pressure/io` | `full` avg10 (% of time *all* tasks stalled on I/O) | Percentage thresholds (`io_pressure`) |
| Free memory | `/proc/meminfo` | — | Percentage thresholds (`memory_usage`) |
| Swap usage | `/proc/meminfo` | — | Percentage thresholds (`swap_usage`), gated on current memory pressure (see below) |
| Process count | `/proc` scan | — | Core-count multiplier (`process_count`: warn `cores*48`, crit `cores*96`) |
| Thread count | `/proc` scan | — | Core-count multiplier (`thread_count`: warn `cores*160`, crit `cores*320`) |
| Per-command RSS (top 10) | `/proc/[pid]/status` | — | Absolute RSS bytes |
| Runnable processes | `/proc` state scan | — | Core-count multiplier (`runnable_processes`: warn `cores*2`, crit `cores*4`) |
| Per-process sustained CPU | `/proc/[pid]/stat` (cumulative ticks vs. elapsed time since `starttime`) | — | Configurable thresholds (`per_process_cpu`: warn 95 % for 10 min, crit 99 % for 30 min; orphaned/deleted-path processes escalate to critical) |
| Stale devices | Zombie + validated `/var/lock` scan | — | Absolute count of *genuinely* stale locks (see below) |

### Pressure stall (PSI) semantics

`/proc/pressure/*` exposes `some` (at least one task stalled — the only CPU
line) and `full` (all tasks stalled — used for memory and I/O). Line selection
is explicit: **cpu → `some`, memory → `full`, io → `full`**; an unavailable
line degrades to `n/a` rather than silently falling back. Stall percentage is
not usage percentage, so `memory_pressure` has its own block (warning 5 /
critical 20) rather than borrowing `memory_usage`'s 80/95 capacity thresholds.
`swap_usage` only warns under *current* memory pressure. Full rationale
(threshold provenance, multi-agent process/thread calibration, stale-lock
validation, swap/memory cross-check):
[docs/dev/machine-hygiene-reference.md](../../docs/dev/machine-hygiene-reference.md).

### Step 2 — Pressure Analysis

Identifies the **primary pressures** — which processes and resources
contribute most to the observed metrics. For each pressure:

- Names the contributing processes (by name, PID, parent, session)
- Attributes pressure to the responsible systemd unit or session where possible
- Quantifies the attributable impact (e.g. "grep consumed 4.4 GB RSS")

### Step 3 — Remediation Proposal

For each identified pressure, proposes **concrete remediation actions**:

| Action type | Description |
|---|---|
| kill | Terminate a runaway process or a critical per-process sustained-CPU (pinned-core) offender, with ancestry verification evidence attached; the explicit approval gate stays mandatory |
| renice | Lower priority of a non-urgent process |
| prune | Close stale sessions, remove stale lock files |
| pace | Suggest throttling concurrent work |

Each action includes the target PID/path, justification, and expected impact.
One action is proposed per distinct target: the same process set suggested by
several elevated metrics (e.g. memory usage and swap) appears once. A renice is
only proposed when it would actually change the target's priority (already at
nice 19 → dropped silently; unreadable nice value → still proposed). Detail:
[docs/dev/machine-hygiene-reference.md](../../docs/dev/machine-hygiene-reference.md).

### Step 4 — Approval Gate

The skill **stops** and presents the full findings (before table, analysis,
proposed actions) to the operator/producer. **No destructive action is
taken** before explicit approval.

Each finding is printed **exactly once per run**, so the numbered
proposed-actions table is the only place actions are listed and every
numbered row maps to exactly one action.

The operator reviews the proposed actions and approves or declines each one.
Only explicitly approved actions are executed.

### Step 5 — Conditional Action Execution

Executes only the **approved subset** of proposed remediation actions.
Tracks and reports which actions were approved vs. declined, and the
outcome of each executed action.

### Step 6 — After Table

Renders an **after table** alongside the before table showing the current
state for each metric, with per-metric priority annotations, and reports
residual/legitimate load (e.g. active test suites, ongoing sessions).

## Scripts

Deterministic scripts under `$(skill_path machine-hygiene)/scripts/`:
`config.py`, `metrics.py`, `pressure_analysis.py`, `tables.py`, `actions.py`
and the `evaluate.py` orchestrator (Steps 1–6). See
[docs/dev/machine-hygiene-reference.md](../../docs/dev/machine-hygiene-reference.md#scripts).

## Configuration

Thresholds are configurable via `config.yaml` in the skill directory
(`~/.pi/agent/skills/machine-hygiene/config.yaml`). Each pressure metric has
its own block (`cpu_pressure`, `memory_pressure`, `io_pressure`);
`memory_usage`/`swap_usage` are `/proc/meminfo` percentages; `process_count`,
`thread_count`, `runnable_processes` and `load_average` are core-count
multipliers; `per_process_cpu` holds the per-process sustained-CPU
thresholds. See the config file and
[docs/dev/machine-hygiene-reference.md](../../docs/dev/machine-hygiene-reference.md#configuration-detail)
for the rationale behind each default.

## Exit Codes

- `0` — Success (diagnosis or approved actions completed)
- `1` — General error (see stderr)
- `2` — Invalid arguments
- `3` — Approval declined / no action executed

## Constraints

- **Linux only** — requires `/proc/pressure/` and standard process tools
  (`/proc` filesystem). Non-Linux hosts degrade gracefully with a warning.
- **Process management scope only** — no cgroup or systemd resource-limiting.
- **Read-only by default** — destructive actions gated behind approval.
- **No direct .worklog mutation** — uses `wl` commands for any side effects.

## Safety

- Kill actions include process ancestry verification (parent, session, uid)
  before execution.
- Zombie process detection is informational only — flagged for approval,
  never auto-remediated.
- All actions are logged with timestamps and outcomes.

## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name machine-hygiene --headline "<1-3 sentence headline summary>" --ac "Machine pressure assessed (CPU/memory/disk) | hygiene report | met" --ac "Safe remediations proposed | remediation list | met" --ac "Actions logged and approval requested where needed | wl comment | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

