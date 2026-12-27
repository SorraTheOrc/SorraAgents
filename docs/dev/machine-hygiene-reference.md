# Machine-hygiene skill — implementation reference

Deep metric-classification detail relocated from `skill/machine-hygiene/SKILL.md`
(reduction tracked by SA-0MWY54ITT00409WU). The SKILL.md is the agent-facing
operational brief; this document preserves the full classification rationale
for maintainers. Threshold behaviour is unchanged.

## Pressure stall (PSI) semantics

`/proc/pressure/*` files expose up to two lines per resource:

- **`some`** — the percentage of the last 10 s during which *at least one*
  task was stalled on the resource. It fires long before capacity is
  exhausted and is the only line the CPU file provides (a CPU is never
  stalled for every task at once).
- **`full`** — the percentage of the last 10 s during which *all* runnable
  tasks were stalled. This is the "nothing made progress" signal and is what
  makes memory and I/O pressure actionable.

Line selection is deliberate and explicit in `metrics.py`
(`_read_proc_pressure(key, which)`): **cpu → `some`, memory → `full`,
io → `full`**. Each metric's `description` in the rendered table names the
selected line and its basis, so a row is self-documenting.

**No fallback.** If the kernel does not expose the requested line (e.g. a
pre-4.20 PSI backport that only ships `some` for memory), the metric
degrades to `n/a` with a description naming the line that was requested —
never a silent fallback to the other line, because mixing `some` and `full`
would misstate severity. The same `n/a` degradation applies on non-Linux
hosts and to kernels without pressure-stall info; the workflow continues and
no metric crashes.

**Stall percentage is not usage percentage.** `memory_usage` (from
`/proc/meminfo`) is a *capacity* figure, so it is calibrated at 80/95 %.
`memory_pressure` (the `full` PSI line) is a *stall* figure: a host can sit
at 50 % RAM and still stall 20 % of wall time under reclaim churn, while 95 %
RAM used with no stalls is not a memory stall problem at all. The two are not
comparable, which is why `memory_pressure` has its own block
(`warning: 5`, `critical: 20`) rather than borrowing the memory-usage
thresholds — the latter would leave the metric permanently green and throw
away the signal.

**Threshold provenance.** `cpu_pressure` (70/85) and `io_pressure` (50/80)
are inherited from the pre-parser-fix configuration and have not yet been
validated against real stall data; `memory_pressure` (5/20) is a starting
calibration for `full`-line semantics. Tune them in `config.yaml` from
observed runs.

## Multi-agent host calibration (process and thread counts)

`process_count` and `thread_count` have their **own** blocks; neither reuses
the `runnable_processes` scheduler thresholds. A herdr multi-agent host runs
16–21 concurrent pi sessions, and each session plus its test/build children
legitimately contributes dozens of processes and ~100+ threads:

- `process_count`: warn `cores * 48`, crit `cores * 96`. On a 16-core host:
  768 / 1536 — a busy 560-process host is green; >1536 is critical.
- `thread_count`: warn `cores * 160`, crit `cores * 320`. On a 16-core host:
  2560 / 5120 — ~2250 threads is green; >5120 is critical.

Both blocks are independently overridable in `config.yaml`, so a thread-heavy
host can be retuned without loosening the process alarm (and vice versa).
This recalibrates the alarm rather than disabling it: values above each
critical multiplier still classify `critical`.

## Per-process sustained-CPU detection (pinned-core finding)

Machine-aggregate metrics cannot see a single process pegging one core for
minutes: a lone spinner is diluted across the load average, contributes
nothing to PSI stall lines, and never moves the process/thread-count
multipliers. The `per_process_cpu` block closes that blind spot.

**Sampling method.** For every PID under the procfs root, cumulative CPU
ticks (`utime + stime`) are read from `/proc/<pid>/stat` and divided by the
process's elapsed wall time since its `starttime` (stat field 22), measured
against `/proc/uptime` (falling back to the `btime` line of `/proc/stat`).
This is a lifetime-average CPU percentage — **no sleeping or repeated
polling is required**, so collection never blocks `evaluate.py`. A minimum
elapsed-time guard applies: a process younger than `warn_minutes` is never
flagged, so short-lived build spikes are not reported as sustained work.
All sampling is parameterisable by `proc_root`, so the fixture-driven tests
exercise it without touching the host `/proc`.

**Thresholds** (config block `per_process_cpu`; 100 % = one fully pinned
core):

- `warn_pct` / `warn_minutes` — warning when a process sustains at least
  `warn_pct` % CPU for at least `warn_minutes` minutes (defaults 95 % / 10
  min).
- `crit_pct` / `crit_minutes` — critical when a process sustains at least
  `crit_pct` % CPU for at least `crit_minutes` minutes (defaults 99 % / 30
  min).

All four keys must be numeric and strictly positive, with `crit_pct >=
warn_pct` and `crit_minutes >= warn_minutes`; invalid values are rejected
with `ValueError` by `config.py`.

**Severity escalation.** A warning-level finding escalates to `critical`
when the process is **orphaned** (`PPID=1`, reparented) or its `cmdline`
references an absolute path that **no longer exists** (a deleted
script/binary). Dead work is strictly more severe than a live active process
at the same CPU level: an orphaned process on a deleted path escalates to
critical while an equivalent live active process stays at warning. The
`per_process_cpu` block lists only processes meeting the warning threshold,
sorted by level then CPU percentage, with per-entry `pid`, `ppid`,
`cpu_pct`, `elapsed_minutes`, `cmdline`, `orphaned`, `missing_path` and
`level`.

The block is mapped by `analyze_pressures()` to a pressure finding naming
the offending PIDs, and rendered in the before/after tables via
`METRIC_ORDER`.

## Stale-lock validation (`/var/lock`)

Each regular file in `/var/lock` is validated before it can count as stale:

1. **Kernel-owned boot locks** (`asound.state.lock`, `card0.lock`,
   `card1.lock`, `card2.lock` — ALSA locks created at boot) are never stale.
2. **Ownership** — root-owned lock files are system/operator-managed and are
   never reported as stale.
3. **Age** — a lock touched within the last 24 h is treated as active.
4. **Owning-process liveness** — when the lock file records a bare PID, a
   live PID means the lock is held; only a dead PID (with age and ownership
   satisfied) is stale.

Only genuinely stale locks increment `stale_lock_files` and feed the
pressure-analysis prune proposal. `actions.py` additionally refuses to
remove stale locks automatically ("stale lock removal is
operator-managed"), as defence in depth, so a misclassified lock is never
removed.

## Swap/memory cross-check

`swap_usage` is a **historical** figure: swap accumulates over days of paging
and stays occupied after pressure has passed. Swap occupancy therefore only
warns when memory is under *current* pressure — `memory_usage` at/above its
warning threshold, or the PSI `memory_pressure` (`full` avg10) at/above its
warning threshold. A warning-level swap reading is escalated to `critical`
when `memory_usage` is critical. If PSI memory data is unavailable, the
capacity figure (`memory_usage`) is the sole signal (graceful degradation).
This is why a host at 69 % swap with 35 % RAM and no memory stalls now reads
green instead of warning.

## Renice proposal detail

A renice is only proposed when it would actually change the target's
priority. The target's current nice value is read from `/proc/<pid>/stat`
(minimum across its PIDs) and named in the justification, e.g. "node consumes
3072 MB RSS (current nice 10)". When every target PID is already at nice 19
(the maximum, so a renice is a no-op) the action is dropped silently. PIDs
whose nice value cannot be read are ignored for that minimum; a target with
no readable nice value is treated as unknown and still proposed.

## Scripts

- `$(skill_path machine-hygiene)/scripts/config.py` — Configuration loader; reads `config.yaml` with fallback defaults.
- `$(skill_path machine-hygiene)/scripts/metrics.py` — Metric collection; gathers system metrics and classifies them.
- `$(skill_path machine-hygiene)/scripts/pressure_analysis.py` — Pressure analysis and remediation proposal.
- `$(skill_path machine-hygiene)/scripts/tables.py` — Before/after table rendering.
- `$(skill_path machine-hygiene)/scripts/actions.py` — Approved remediation execution (kill, renice, prune).
- `$(skill_path machine-hygiene)/scripts/evaluate.py` — Main orchestrator; runs Steps 1–6.

## Configuration detail

Each pressure metric has its own block: `cpu_pressure`, `memory_pressure`
and `io_pressure` apply to the `avg10` value of the PSI line named in the
metric table; `memory_usage` and `swap_usage` are `/proc/meminfo`
percentages; `process_count`, `thread_count`, `runnable_processes` and
`load_average` are core-count multipliers; `per_process_cpu` holds the
per-process sustained-CPU thresholds (`warn_pct`, `warn_minutes`,
`crit_pct`, `crit_minutes`). Threshold provenance, the
`some` vs `full` rationale, the multi-agent calibration, the pinned-core
finding, stale-lock validation and the swap/memory cross-check are
documented both above and in `config.yaml`.
