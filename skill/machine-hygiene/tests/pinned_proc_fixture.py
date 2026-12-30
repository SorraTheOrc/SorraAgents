"""Synthetic /proc fixture builder for machine-hygiene pinned-core tests.

Builds a self-contained procfs tree so per-process CPU detection can be
exercised against deterministic data without touching the host ``/proc``.
Every sampling function under test accepts a ``proc_root`` parameter (see the
existing fixture pattern in ``pressure_analysis.py``), so the fixture root is
passed straight through.

Files written by :func:`write_green_aggregates`:

- ``<root>/loadavg``, ``<root>/pressure/{cpu,memory,io}``, ``<root>/meminfo``
  — aggregate metrics kept green so a per-process finding is the only pressure.
- ``<root>/uptime`` and ``<root>/stat`` (btime) — so elapsed wall time since a
  process's ``starttime`` can be derived from either source.

:func:`write_process` writes ``<root>/<pid>/{stat,status,cmdline}`` with
cumulative CPU ticks computed from the requested CPU percentage and process
age, splitting the ticks across ``utime`` and ``stime`` so a parser reading
only one field is caught.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

try:
    HZ = int(os.sysconf("SC_CLK_TCK"))
except (AttributeError, ValueError, OSError, KeyError):  # pragma: no cover
    HZ = 100


def write_green_aggregates(root: Path, *, uptime: float = 100000.0) -> None:
    """Write aggregate metric files that classify as ``low`` on any host."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "loadavg").write_text(
        "0.50 0.40 0.30 1/120 12345\n", encoding="utf-8"
    )
    (root / "uptime").write_text(
        f"{uptime:.2f} {uptime * 0.9:.2f}\n", encoding="utf-8"
    )
    (root / "stat").write_text(
        "cpu  0 0 0 0 0 0 0 0 0 0\n"
        f"btime {int(time.time() - uptime)}\n",
        encoding="utf-8",
    )
    (root / "meminfo").write_text(
        "MemTotal:       16384000 kB\n"
        "MemFree:         8192000 kB\n"
        "MemAvailable:   12288000 kB\n"
        "Buffers:          100000 kB\n"
        "Cached:          1000000 kB\n"
        "SwapTotal:             0 kB\n"
        "SwapFree:              0 kB\n",
        encoding="utf-8",
    )
    pressure = root / "pressure"
    pressure.mkdir(exist_ok=True)
    (pressure / "cpu").write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n", encoding="utf-8"
    )
    for key in ("memory", "io"):
        (pressure / key).write_text(
            "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
            "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
            encoding="utf-8",
        )


def _stat_line(
    pid: int,
    comm: str,
    *,
    state: str,
    ppid: int,
    pgrp: int,
    session: int,
    utime: int,
    stime: int,
    nice: int,
    num_threads: int,
    starttime: int,
) -> str:
    """Build a ``/proc/<pid>/stat`` line with fields at their kernel offsets."""
    fields = [state, str(ppid), str(pgrp), str(session)]
    fields += ["0"] * 7                    # tty_nr..cmajflt (fields 7-13)
    fields += [str(utime), str(stime)]     # utime, stime (fields 14, 15)
    fields += ["0", "0"]                   # cutime, cstime (16, 17)
    fields += ["20", str(nice)]            # priority, nice (18, 19)
    fields += [str(num_threads), "0"]      # num_threads, itrealvalue (20, 21)
    fields += [str(starttime)]             # starttime (22)
    fields += ["0", "0"]                   # vsize, rss (23, 24)
    return f"{pid} ({comm}) " + " ".join(fields) + "\n"


def write_process(
    root: Path,
    pid: int,
    *,
    name: str,
    ppid: int,
    cpu_pct: float,
    elapsed_minutes: float,
    uptime: float = 100000.0,
    cmdline: str = "",
    uid: int = 1000,
    session: int = 99,
    nice: int = 0,
    state: str = "R",
    num_threads: int = 1,
    rss_kb: int = 1024,
    cgroup_unit: str | None = None,
) -> dict[str, float]:
    """Create a fixture process with CPU time implying *cpu_pct* over its life.

    ``utime + stime`` is split between the two fields (1/3, 2/3) so a parser
    that reads only one is caught. ``starttime`` is placed *elapsed_minutes*
    before *uptime* (in clock ticks). Returns the computed values.
    """
    root = Path(root)
    proc_dir = root / str(pid)
    proc_dir.mkdir(parents=True, exist_ok=True)

    elapsed_seconds = elapsed_minutes * 60.0
    total_ticks = int(round(cpu_pct / 100.0 * elapsed_seconds * HZ))
    utime = total_ticks // 3
    stime = total_ticks - utime
    starttime = max(0, int(round((uptime - elapsed_seconds) * HZ)))

    (proc_dir / "status").write_text(
        f"Name:\t{name}\n"
        f"State:\t{state} (running)\n"
        f"Pid:\t{pid}\n"
        f"PPid:\t{ppid}\n"
        f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
        f"VmRSS:\t{rss_kb} kB\n"
        f"Threads:\t{num_threads}\n",
        encoding="utf-8",
    )
    (proc_dir / "stat").write_text(
        _stat_line(
            pid,
            name,
            state=state,
            ppid=ppid,
            pgrp=ppid,
            session=session,
            utime=utime,
            stime=stime,
            nice=nice,
            num_threads=num_threads,
            starttime=starttime,
        ),
        encoding="utf-8",
    )
    if cmdline:
        (proc_dir / "cmdline").write_text(
            cmdline.replace(" ", "\x00") + "\x00", encoding="utf-8"
        )
    else:
        (proc_dir / "cmdline").write_text("", encoding="utf-8")
    if cgroup_unit:
        (proc_dir / "cgroup").write_text(
            f"0::/system.slice/{cgroup_unit}\n", encoding="utf-8"
        )
    return {
        "utime": utime,
        "stime": stime,
        "starttime": starttime,
        "elapsed_seconds": elapsed_seconds,
    }
