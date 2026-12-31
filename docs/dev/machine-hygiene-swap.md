# Machine hygiene — swap pressure record

Host-level swap-pressure investigation for the laptop running many concurrent pi
agent sessions. This file is the durable record so the investigation survives a
rebuild: measured evidence, the evaluated remediation options, and the
producer's decision (when made).

Work item: SA-0MXN3WQVD003M95U (parent: SA-0MXI99HI1002QRSH,
discovered from the 2026-12-10 RCA — `wl` hang while the host thrashed against
a fully committed swap file).

## Measured evidence

### Baseline — 2026-12-14 09:50 (recorded at item creation)

```text
$ free -h        # Swap: 8.0Gi total, 7.9Gi used, ~100Mi free
$ pgrep -cf run-pi-agent.sh   # 33 concurrent agent sessions
$ ps -eo rss,comm --sort=-rss # top: node 580 MB, node 204 MB, ~10x pi ~190 MB
$ cat /proc/sys/vm/swappiness # 60
$ vmstat 1 5                  # si/so ~0 at idle, host otherwise 97% idle
```

### Re-measurement — 2026-12-31 ~20:05 UTC (this investigation)

```text
$ free -h
               total        used        free      shared  buff/cache   available
Mem:            29Gi       7.6Gi        12Gi       535Mi        10Gi        21Gi
Swap:          8.0Gi       7.1Gi       928Mi

$ vmstat 1 5        # si/so — burst at start, near zero afterwards
 r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa
13  0 7438160 12787612 2803616 8344064   35   97   825  3950 11049    5 29  6 65
11  0 7438116 12821840 2803688 8344348   44    0    44  2568 18742   63 13 25  0
10  0 7438096 12887772 2803748 8344740   28    0    40  2492 18469   55 14 31  0
 9  0 7438080 12998060 2803816 8345028    8    0     8  2680 18208   52 12 35  0
13  0 7438076 13097432 2803864 8345668    0    0     0  1976 18368   54 13 33  0

$ pgrep -cf run-pi-agent.sh   # 9 concurrent agent sessions (down from 33)
$ cat /proc/sys/vm/swappiness # 60
$ swapon --show               # /swap.img file 8G, 7.1G used, prio -1
```

Top 10 resident (RSS):

```text
 793.1 MB  node
 343.5 MB  python3
 182.7 MB  node
 171.2 MB  pi
 162.2 MB  node
 160.7 MB  node
 160.6 MB  pi
 160.6 MB  pi
 156.5 MB  node
 154.7 MB  node
```

Top 10 swap consumers (`/proc/[pid]/status` VmSwap):

```text
 490.8 MB  node
 120.5 MB  node
  77.1 MB  node
  76.7 MB  pi
  71.9 MB  pi
  71.7 MB  gnome-shell
  63.2 MB  pi
  55.4 MB  pi
  54.8 MB  pi
  53.8 MB  node
```

### Analysis

- Swap is 89% committed (7.1 GiB of 8 GiB) but the host is **not** chronically
  short of RAM: 12 GiB free, si/so collapses to ~0 within seconds, and the host
  is otherwise mostly idle. Pressure is **bursty**, not steady-state.
- The 2026-12-14 RCA correlated the thrash with **33 concurrent agent
  sessions** plus multiple concurrent pushes packing ~50 MB JSONL blobs. At the
  current 9 sessions the same workload shows near-zero swap I/O.
- Swapped memory is dominated by long-lived `node`/`pi` sessions — pages that
  were faulted out during earlier bursts and have not been touched since. High
  swap *usage* alone is therefore not a failure signal; sustained `si/so` under
  load is.

## Remediation options (evaluated 2026-12-31)

| Option | What it needs | Cost | Risk | Reversibility | Measurable success criterion |
|---|---|---|---|---|---|
| **(a) Bound concurrent agent sessions** — cap the number of simultaneous pi/`implement.py drive` sessions (herdr downtime/worker concurrency) | No sudo. There is currently **no** concurrency knob in `.pi-config/agent/settings.json` or the dispatcher scripts — the cap would be expressed as a new dispatcher setting (repo-tracked) or an operator dispatch policy in herdr | Reduced parallelism; longer batch completion times | Low — bounds the burst trigger directly without touching system state | Easy — revert the setting; no system state changed | Peak concurrent session count ≤ cap during batch runs; `free -h` swap usage stays below ~60%; no sustained `si/so` > 0 during concurrent pushes |
| **(b) Enlarge swap file and/or lower `vm.swappiness`** — e.g. 8G→16G swapfile, `vm.swappiness` 60→10 | sudo. Host-only: `mkswap`/`swapon` on a larger `/swap.img` + `/etc/fstab` entry; swappiness persisted via `/etc/sysctl.d/99-swappiness.conf` (not repo-tracked — recorded here so it survives a rebuild) | ~8 GiB extra disk; sysctl change affects all workloads on the host | Medium — enlarging swap can *prolong* thrashing instead of preventing it (masks the burst trigger); lower swappiness can bring the OOM killer forward under genuine RAM pressure | Easy — remove/resize the swapfile, delete the sysctl file, restore `swappiness=60` | After the change, `free -h` shows ≥ 50% swap headroom; `si/so` remains near 0 under a concurrent-push load that previously thrashed |
| **(c) Accept the current state** with a written rationale | Nothing | None | Recurrence of the 2026-12-10 RCA (`wl` hang) whenever ~30+ sessions push JSONL blobs concurrently | N/A | Rationale documented here; machine-hygiene evaluation run before each large batch flags regression |

**Recommended:** (a) bound concurrent agent sessions — smallest blast radius,
cheapest to reverse, and it targets the measured trigger (session-count bursts)
rather than the symptom (committed swap).

## Decision status

**PENDING — no producer approval recorded yet.** This investigation ran as a
headless driven session with no approver available, so per the work-item AC it
recorded the three options as a `question:` comment on SA-0MXN3WQVD003M95U, set
`needsProducerReview`, and applied **nothing** (no session cap, no swap/sysctl
change). When the producer decides, the chosen option, approver and timestamp
must be recorded verbatim in the work-item comment thread, and — if host-only —
the exact commands/config diff plus a post-change `free -h` and session count
added to this file.
