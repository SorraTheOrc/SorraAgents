#!/usr/bin/env python3
"""
Machine-hygiene metrics collection module.

Collects system performance metrics and classifies them against
configurable thresholds. Gracefully handles non-Linux platforms where
``/proc/pressure/`` is unavailable.

Usage
-----
    from metrics import collect_metrics

    metrics = collect_metrics()
    for name, info in metrics.items():
        print(f"{name}: {info['value']} ({info['status']})")
"""

import importlib.util
import os
import time
from typing import Any

# ---------------------------------------------------------------------------
# Config loading (importlib by path — avoids shadowing a bare ``config``)
# ---------------------------------------------------------------------------
_SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_config_module():
    """Load the sibling ``scripts/config.py`` under a unique module name."""
    spec = importlib.util.spec_from_file_location(
        "machine_hygiene_config", os.path.join(_SKILL_DIR, "scripts", "config.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_config = _load_config_module()
load_config = _config.load_config


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------

_STATUS_SYMBOLS = {
    "low": "🟢",
    "warning": "🟡",
    "critical": "🔴",
}


def classify_metric(value: float, thresholds: dict[str, float]) -> dict[str, Any]:
    """Classify a metric value against low/warning/critical thresholds.

    Args:
        value: The numeric metric value to classify.
        thresholds: Dict with keys ``low``, ``warning``, ``critical``.
            ``warning`` is the lower bound of the warning range and
            ``critical`` the lower bound of the critical range.

    Returns
    -------
    dict
        ``{value, status, symbol, description}``.
    """
    crit = thresholds.get("critical", float("inf"))
    warn = thresholds.get("warning", crit)

    if value >= crit:
        status = "critical"
    elif value >= warn:
        status = "warning"
    else:
        status = "low"

    return {
        "value": value,
        "status": status,
        "symbol": _STATUS_SYMBOLS[status],
        "description": "",  # filled in by caller
    }


def _multiplier_thresholds(base_cfg: dict[str, float], cores: int) -> dict[str, float]:
    """Derive absolute thresholds from core multipliers."""
    warn = cores * base_cfg.get("warning_multiplier", float("inf"))
    crit = cores * base_cfg.get("critical_multiplier", float("inf"))
    return {"low": 0, "warning": warn, "critical": crit}


def _classify_swap_usage(
    swap_pct: float,
    memory_used_pct: float,
    memory_pressure: float | None,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Classify swap occupancy gated on *current* memory pressure.

    Swap occupancy is a historical figure: pages accumulate over days of
    paging and stay in swap after pressure has passed. It is therefore only
    allowed to warn when memory is under current pressure — either
    ``memory_usage`` (capacity) or the PSI ``memory_pressure`` ``full`` line
    (stall percentage) sits at/above its own warning threshold. When PSI
    memory data is unavailable the capacity figure is the sole signal
    (graceful degradation).

    Returns ``{status, gated, escalated}``:

    - ``gated`` — swap was downgraded to ``low`` because memory is not under
      pressure (historical accumulation);
    - ``escalated`` — ``memory_usage`` is critical, so a warning-level swap
      reading is escalated to ``critical``.
    """
    swap_level = classify_metric(swap_pct, cfg["swap_usage"])["status"]
    mem_level = classify_metric(memory_used_pct, cfg["memory_usage"])["status"]
    if memory_pressure is None:
        pressure_level = None
    else:
        pressure_level = classify_metric(
            memory_pressure, cfg["memory_pressure"]
        )["status"]

    memory_under_pressure = mem_level != "low" or (
        pressure_level is not None and pressure_level != "low"
    )
    if not memory_under_pressure:
        # Swap occupancy without current pressure is not actionable.
        return {"status": "low", "gated": True, "escalated": False}
    if swap_level == "low":
        return {"status": "low", "gated": False, "escalated": False}
    if mem_level == "critical":
        return {
            "status": "critical",
            "gated": False,
            "escalated": swap_level != "critical",
        }
    return {"status": swap_level, "gated": False, "escalated": False}


# ---------------------------------------------------------------------------
# Raw data collectors
# ---------------------------------------------------------------------------

def _read_file_lines(path: str) -> list[str] | None:
    """Read a file and return lines, or None on failure."""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readlines()
    except (FileNotFoundError, PermissionError, OSError):
        return None


#: PSI line selectors — ``some`` (at least one task stalled) and ``full``
#: (all tasks stalled). The value is the line prefix in /proc/pressure/*.
_PSI_LINES = {"some": "some ", "full": "full "}

#: Human-readable basis for each PSI line, used in metric descriptions.
_PSI_BASIS = {
    "some": "% of time any task stalled",
    "full": "% of time all tasks stalled",
}


def _read_proc_pressure(key: str, which: str = "some", proc_root: str = "/proc") -> float | None:
    """Read a PSI stall percentage from ``/proc/pressure/<key>``.

    Pressure stall information (PSI) files expose up to two lines:

    * ``some`` — at least one task was stalled on the resource;
    * ``full`` — *all* tasks were stalled (the CPU file has no ``full``
      line, because a CPU is never entirely idle-stalled for every task).

    ``which`` selects the line and ``avg10`` (the 10-second rolling
    percentage) is returned. There is **no fallback** between the lines: a
    requested ``full`` line the kernel does not expose returns ``None``
    rather than silently reporting the less severe ``some`` value, because
    mixing the two would misstate severity.

    Args:
        key: The pressure resource — ``cpu``, ``memory`` or ``io``.
        which: Which PSI line to read — ``some`` (default) or ``full``.
        proc_root: The procfs mount point (overridable for fixture tests).

    Returns
    -------
    float | None
        The ``avg10`` stall percentage, or ``None`` when the file is
        missing, empty or unparsable, or the requested line is absent.

    Raises
    ------
    ValueError
        If ``which`` is not ``some`` or ``full`` (a programming error).
    """
    if which not in _PSI_LINES:
        raise ValueError(
            f"which must be one of {sorted(_PSI_LINES)}, got {which!r}"
        )

    lines = _read_file_lines(os.path.join(proc_root, "pressure", key))
    if not lines:
        return None

    prefix = _PSI_LINES[which]
    for line in lines:
        if not line.startswith(prefix):
            continue
        for token in line.split():
            if not token.startswith("avg10="):
                continue
            try:
                return float(token.split("=", 1)[1])
            except ValueError:
                return None
        # The requested line is present but carries no avg10 token.
        return None
    return None


def _get_core_count() -> int:
    """Return the number of online CPU cores (never less than 1)."""
    try:
        return os.cpu_count() or 1
    except Exception:  # noqa: BLE001
        return 1


def _get_load_average(proc_root: str = "/proc") -> float:
    """Return the 1-minute load average, or 0.0 when unavailable."""
    try:
        with open(os.path.join(proc_root, "loadavg"), encoding="utf-8") as fh:
            return float(fh.read().split()[0])
    except (FileNotFoundError, ValueError, IndexError, OSError):
        return 0.0


def _get_memory_info(proc_root: str = "/proc") -> dict[str, float]:
    """Read ``/proc/meminfo`` and return memory statistics in MB."""
    result = {
        "total_mb": 0.0,
        "free_mb": 0.0,
        "available_mb": 0.0,
        "buffers_mb": 0.0,
        "cached_mb": 0.0,
        "swap_total_mb": 0.0,
        "swap_free_mb": 0.0,
    }
    lines = _read_file_lines(os.path.join(proc_root, "meminfo"))
    if lines is None:
        return result

    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].rstrip(":")
        try:
            mb = int(parts[1]) / 1024.0
        except ValueError:
            continue
        mapping = {
            "MemTotal": "total_mb",
            "MemFree": "free_mb",
            "MemAvailable": "available_mb",
            "Buffers": "buffers_mb",
            "Cached": "cached_mb",
            "SwapTotal": "swap_total_mb",
            "SwapFree": "swap_free_mb",
        }
        if name in mapping:
            result[mapping[name]] = mb
    return result


def _get_process_counts(proc_root: str = "/proc") -> tuple[int, int]:
    """Count total processes and total threads.

    Returns ``(process_count, thread_count)``.
    """
    proc_count = 0
    thread_count = 0
    try:
        for entry in os.listdir(proc_root):
            if entry.isdigit():
                proc_count += 1
                status_lines = _read_file_lines(
                    os.path.join(proc_root, entry, "status")
                )
                if status_lines:
                    for line in status_lines:
                        if line.startswith("Threads:"):
                            try:
                                thread_count += int(line.split()[1])
                            except (IndexError, ValueError):
                                pass
    except (PermissionError, OSError):
        pass
    return proc_count, thread_count


def _get_rss_top10(proc_root: str = "/proc") -> list[dict[str, Any]]:
    """Aggregate per-process RSS by **process name**, top 10 by total RSS.

    Each returned dict has ``name``, ``total_rss_bytes``, ``process_count``
    and ``pids`` (a list of ``(pid, rss_bytes)`` tuples).
    """
    aggregates: dict[str, dict[str, Any]] = {}

    try:
        for entry in os.listdir(proc_root):
            if not entry.isdigit():
                continue
            pid = int(entry)
            status_lines = _read_file_lines(
                os.path.join(proc_root, entry, "status")
            )
            if status_lines is None:
                continue
            proc_name = ""
            rss_kb = 0
            for line in status_lines:
                if line.startswith("Name:"):
                    proc_name = line.split(None, 1)[1].strip()
                elif line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        rss_kb = int(parts[1])
            if not proc_name:
                continue

            rss_bytes = rss_kb * 1024
            agg = aggregates.setdefault(
                proc_name,
                {"total_rss_bytes": 0, "process_count": 0, "pids": []},
            )
            agg["total_rss_bytes"] += rss_bytes
            agg["process_count"] += 1
            agg["pids"].append((pid, rss_bytes))
    except (PermissionError, OSError):
        pass

    sorted_items = sorted(
        aggregates.items(),
        key=lambda item: item[1]["total_rss_bytes"],
        reverse=True,
    )[:10]

    return [
        {
            "name": name,
            "total_rss_bytes": info["total_rss_bytes"],
            "process_count": info["process_count"],
            "pids": info["pids"],
        }
        for name, info in sorted_items
    ]


#: Lock files created by the ALSA kernel driver at boot. They are permanently
#: present, root-owned and never stale — they must never be reported or pruned.
KERNEL_LOCK_FILES = frozenset({
    "asound.state.lock",
    "card0.lock",
    "card1.lock",
    "card2.lock",
})

#: Minimum age before an unheld, non-root, non-kernel lock file is stale.
DEFAULT_STALE_LOCK_AGE_SECONDS = 24 * 60 * 60


def _scan_lock_files(lock_dir: str) -> list[str]:
    """Return the regular-file paths directly inside *lock_dir*.

    Best effort: a missing or unreadable directory yields an empty list.
    """
    paths: list[str] = []
    try:
        with os.scandir(lock_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_file():
                        paths.append(entry.path)
                except OSError:
                    continue
    except (FileNotFoundError, PermissionError, OSError):
        return []
    return paths


def _lock_file_pid(path: str) -> int | None:
    """Return the PID recorded in a lock file, when its content is one.

    Many lock files hold a bare PID (optionally newline-terminated). Only a
    short, wholly numeric payload is treated as a PID — binary lock payloads
    (e.g. ALSA's) must not be misread as an owner.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read(64)
    except OSError:
        return None
    token = text.strip()
    if not token or len(token) > 10 or not token.isdigit():
        return None
    pid = int(token)
    return pid if pid > 0 else None


def _pid_is_alive(pid: int, proc_root: str = "/proc") -> bool:
    """Return True when *pid* still has a ``/proc/<pid>`` entry."""
    return os.path.isdir(os.path.join(proc_root, str(pid)))


def _classify_lock_file(
    path: str,
    *,
    now: float | None = None,
    min_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
    proc_root: str = "/proc",
    stat_fn=os.stat,
    pid_alive_fn=None,
) -> dict[str, Any]:
    """Decide whether a ``/var/lock`` entry is genuinely stale.

    A lock is stale only when it is **not** a known kernel boot lock, **not**
    root-owned, **older** than *min_age_seconds*, and its recorded owning PID
    (when present) is no longer running. Each rejection carries a ``reason``.

    Returns ``{path, stale, reason, age_seconds, uid, pid}``.
    """
    alive = pid_alive_fn or (
        lambda candidate: _pid_is_alive(candidate, proc_root)
    )
    if now is None:
        now = time.time()

    name = os.path.basename(path)
    detail: dict[str, Any] = {
        "path": path, "stale": False, "reason": "",
        "age_seconds": None, "uid": None, "pid": None,
    }
    try:
        st = stat_fn(path)
        uid = st.st_uid
        age = max(0.0, now - st.st_mtime)
    except OSError as exc:
        detail["reason"] = f"unreadable: {exc}"
        return detail

    pid = _lock_file_pid(path)
    detail.update(uid=uid, pid=pid, age_seconds=round(age, 1))

    if name in KERNEL_LOCK_FILES:
        detail["reason"] = "known kernel-owned boot lock (ALSA)"
        return detail
    if uid == 0:
        detail["reason"] = "root-owned (operator/system-managed)"
        return detail
    if age < min_age_seconds:
        detail["reason"] = f"recent (age {age:.0f}s < {min_age_seconds:.0f}s)"
        return detail
    if pid is not None and alive(pid):
        detail["reason"] = f"owning process {pid} is alive"
        return detail

    detail["stale"] = True
    if pid is not None:
        detail["reason"] = f"age {age:.0f}s and owning process {pid} is dead"
    else:
        detail["reason"] = f"age {age:.0f}s with no owning PID"
    return detail


def _inspect_lock_files(
    lock_dir: str = "/var/lock",
    *,
    now: float | None = None,
    min_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
    proc_root: str = "/proc",
    stat_fn=os.stat,
    pid_alive_fn=None,
) -> list[dict[str, Any]]:
    """Classify every regular file in *lock_dir* (stale and non-stale)."""
    if now is None:
        now = time.time()
    return [
        _classify_lock_file(
            path, now=now, min_age_seconds=min_age_seconds,
            proc_root=proc_root, stat_fn=stat_fn, pid_alive_fn=pid_alive_fn,
        )
        for path in _scan_lock_files(lock_dir)
    ]


def _find_stale_lock_files(
    lock_dir: str = "/var/lock",
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Return only the genuinely stale entries in *lock_dir*."""
    return [
        detail for detail in _inspect_lock_files(lock_dir, **kwargs)
        if detail["stale"]
    ]


def _detect_stale_devices(
    lock_dir: str = "/var/lock", proc_root: str = "/proc"
) -> dict[str, Any]:
    """Detect zombie processes and *genuinely* stale lock files.

    Returns ``{zombie_count, zombie_details, lock_files,
    lock_file_details, lock_files_inspected}``. ``lock_files`` contains only
    stale entries — kernel-owned boot locks, root-owned locks, recently
    touched files and locks whose recorded owner is alive are excluded.
    """
    zombies: list[tuple[int, str]] = []

    try:
        for entry in os.listdir(proc_root):
            if not entry.isdigit():
                continue
            status_lines = _read_file_lines(
                os.path.join(proc_root, entry, "status")
            )
            if status_lines is None:
                continue
            proc_name = ""
            state = ""
            for line in status_lines:
                if line.startswith("Name:"):
                    proc_name = line.split(None, 1)[1].strip()
                elif line.startswith("State:"):
                    state = line.split(None, 1)[1].strip()
            if state.startswith("Z"):
                zombies.append((int(entry), proc_name))
    except (PermissionError, OSError):
        pass

    inspections = _inspect_lock_files(lock_dir) if os.path.isdir(lock_dir) else []
    stale_details = [detail for detail in inspections if detail["stale"]]

    return {
        "zombie_count": len(zombies),
        "zombie_details": zombies,
        "lock_files": [detail["path"] for detail in stale_details],
        "lock_file_details": stale_details,
        "lock_files_inspected": len(inspections),
    }


def _get_runnable_count(proc_root: str = "/proc") -> int:
    """Count processes in R (runnable) or D (uninterruptible sleep) state."""
    count = 0
    try:
        for entry in os.listdir(proc_root):
            if not entry.isdigit():
                continue
            status_lines = _read_file_lines(
                os.path.join(proc_root, entry, "status")
            )
            if status_lines is None:
                continue
            for line in status_lines:
                if line.startswith("State:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1][0] in ("R", "D"):
                        count += 1
                    break
    except (PermissionError, OSError):
        pass
    return count


# ---------------------------------------------------------------------------
# Per-process sustained-CPU detection (pinned-core finding)
# ---------------------------------------------------------------------------

def _get_clock_ticks() -> int:
    """Return the user-tick frequency (``SC_CLK_TCK``), defaulting to 100."""
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError, KeyError):
        return 100


def _get_proc_uptime_seconds(proc_root: str = "/proc") -> float | None:
    """Return host uptime in seconds, or ``None`` when it cannot be derived.

    Prefers ``/proc/uptime``; falls back to the ``btime`` line of
    ``/proc/stat`` (wall clock minus boot epoch).
    """
    lines = _read_file_lines(os.path.join(proc_root, "uptime"))
    if lines:
        try:
            value = float(lines[0].split()[0])
            if value > 0:
                return value
        except (IndexError, ValueError):
            pass
    stat_lines = _read_file_lines(os.path.join(proc_root, "stat"))
    if stat_lines:
        for line in stat_lines:
            if line.startswith("btime "):
                try:
                    return max(0.0, time.time() - float(line.split()[1]))
                except (IndexError, ValueError):
                    return None
    return None


def _parse_proc_stat(pid: int, proc_root: str = "/proc") -> dict[str, int] | None:
    """Parse the ``stat`` fields needed for sustained-CPU sampling.

    Returns ``{state, ppid, utime, stime, starttime}`` (tick counts and the
    process start time in ticks since boot), or ``None`` when the file is
    missing or unparsable. Parsing is anchored on the last ``)`` because
    ``comm`` (field 2) may itself contain spaces or parentheses.
    """
    lines = _read_file_lines(os.path.join(proc_root, str(pid), "stat"))
    if not lines:
        return None
    text = lines[0]
    close = text.rfind(")")
    if close == -1:
        return None
    fields = text[close + 2:].split()
    # fields[0] is stat field 3 (state); utime/stime/starttime are fields
    # 14/15/22, i.e. indices 11/12/19.
    if len(fields) <= 19:
        return None
    try:
        return {
            "state": fields[0],
            "ppid": int(fields[1]),
            "utime": int(fields[11]),
            "stime": int(fields[12]),
            "starttime": int(fields[19]),
        }
    except ValueError:
        return None


def _read_cmdline(pid: int, proc_root: str = "/proc") -> str:
    """Return the NUL-separated cmdline of *pid* joined with spaces."""
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"),
                  encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except (FileNotFoundError, PermissionError, OSError):
        return ""
    return " ".join(token for token in text.split("\x00") if token).strip()


def _references_missing_path(cmdline: str) -> bool:
    """Return True when *cmdline* cites an absolute path that no longer exists.

    Only plain absolute-path tokens are checked — a deleted script/binary is
    the signal this looks for ("dead work"), not merely a process that takes
    unusual arguments.
    """
    for token in cmdline.split():
        if not token.startswith("/"):
            continue
        try:
            if not os.path.exists(token):
                return True
        except OSError:
            continue
    return False


def _classify_process_cpu(
    cpu_pct: float,
    elapsed_minutes: float,
    orphaned: bool,
    missing_path: bool,
    cfg: dict[str, Any],
) -> str:
    """Classify one process against the ``per_process_cpu`` thresholds.

    Returns ``low``/``warning``/``critical``. A sustained warning-level
    finding escalates to ``critical`` when the process is orphaned
    (``PPID=1``, reparented) or references a deleted path — dead work is
    strictly more severe than a live active process at the same CPU level.
    """
    th = cfg["per_process_cpu"]
    warn_pct = float(th["warn_pct"])
    warn_minutes = float(th["warn_minutes"])
    crit_pct = float(th["crit_pct"])
    crit_minutes = float(th["crit_minutes"])

    # Minimum elapsed-time guard: a short-lived spike is not sustained work.
    if cpu_pct < warn_pct or elapsed_minutes < warn_minutes:
        return "low"
    if cpu_pct >= crit_pct and elapsed_minutes >= crit_minutes:
        return "critical"
    if orphaned or missing_path:
        return "critical"
    return "warning"


def _sample_per_process_cpu(
    proc_root: str, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    """Sample per-PID CPU from ``/proc/<pid>/stat`` for *proc_root*.

    Cumulative CPU ticks (``utime + stime``) are divided by the process's
    elapsed wall time since ``starttime`` (field 22), measured against
    ``/proc/uptime`` (falling back to ``btime``). No sleeping or repeated
    polling is needed, so collection never blocks ``evaluate.py``.

    Only processes meeting the warning threshold (``warning``/``critical``
    level) are returned, sorted by level then CPU percentage descending.
    """
    uptime_seconds = _get_proc_uptime_seconds(proc_root)
    if uptime_seconds is None or uptime_seconds <= 0:
        return []
    hz = _get_clock_ticks()

    try:
        entries = [e for e in os.listdir(proc_root) if e.isdigit()]
    except (FileNotFoundError, PermissionError, OSError):
        return []

    flagged: list[dict[str, Any]] = []
    for name in entries:
        stat = _parse_proc_stat(int(name), proc_root)
        if stat is None:
            continue
        elapsed_seconds = uptime_seconds - stat["starttime"] / hz
        if elapsed_seconds <= 0:
            continue
        cpu_ticks = stat["utime"] + stat["stime"]
        cpu_pct = cpu_ticks / hz / elapsed_seconds * 100.0
        elapsed_minutes = elapsed_seconds / 60.0
        orphaned = stat["ppid"] == 1
        cmdline = _read_cmdline(int(name), proc_root)
        missing_path = _references_missing_path(cmdline)
        level = _classify_process_cpu(
            cpu_pct, elapsed_minutes, orphaned, missing_path, cfg
        )
        if level == "low":
            continue
        flagged.append({
            "pid": int(name),
            "ppid": stat["ppid"],
            "cpu_pct": round(cpu_pct, 1),
            "elapsed_minutes": round(elapsed_minutes, 1),
            "cmdline": cmdline,
            "orphaned": orphaned,
            "missing_path": missing_path,
            "level": level,
        })

    severity = {"critical": 2, "warning": 1}
    flagged.sort(
        key=lambda entry: (
            -severity.get(entry["level"], 0),
            -entry["cpu_pct"],
            entry["pid"],
        )
    )
    return flagged


def _build_per_process_cpu_block(
    entries: list[dict[str, Any]], cfg: dict[str, Any]
) -> dict[str, Any]:
    """Render the ``per_process_cpu`` metrics block from *entries*."""
    th = cfg["per_process_cpu"]
    warn_pct = float(th["warn_pct"])
    warn_minutes = float(th["warn_minutes"])
    crit_pct = float(th["crit_pct"])
    crit_minutes = float(th["crit_minutes"])
    bounds = (
        f"warn: {warn_pct:g}% for {warn_minutes:g} min, "
        f"crit: {crit_pct:g}% for {crit_minutes:g} min"
    )
    if not entries:
        return {
            "value": [],
            "status": "low",
            "description": (
                "No process above the per-process sustained-CPU thresholds "
                f"({bounds})"
            ),
        }

    worst = entries[0]
    status = "critical" if any(
        entry["level"] == "critical" for entry in entries
    ) else "warning"
    detail = (
        f"PID {worst['pid']} at {worst['cpu_pct']}% CPU for "
        f"{worst['elapsed_minutes']} min"
    )
    if worst["orphaned"]:
        detail += ", orphaned"
    if worst["missing_path"]:
        detail += ", missing path"
    return {
        "value": entries,
        "status": status,
        "description": (
            f"{len(entries)} process(es) above per-process sustained-CPU "
            f"thresholds ({bounds}); worst: {detail}"
        ),
    }


# ---------------------------------------------------------------------------
# Main collection function
# ---------------------------------------------------------------------------

def collect_metrics(proc_root: str = "/proc") -> dict[str, Any]:
    """Collect and classify all system performance metrics.

    Args:
        proc_root: The procfs mount point to sample (``/proc`` by default).
            Overridable so the per-process and aggregate collectors can be
            exercised against synthetic fixtures without touching the host.

    Returns
    -------
    dict
        ``metric_name -> {value, status, description, symbol}``.
    """
    cfg = load_config()
    cores = _get_core_count()
    metrics: dict[str, Any] = {}

    load_thresholds = _multiplier_thresholds(cfg["load_average"], cores)
    runnable_thresholds = _multiplier_thresholds(cfg["runnable_processes"], cores)
    process_thresholds = _multiplier_thresholds(cfg["process_count"], cores)
    thread_thresholds = _multiplier_thresholds(cfg["thread_count"], cores)

    # --- Load average ---
    load = _get_load_average(proc_root)
    metrics["load_average"] = {
        "value": round(load, 2),
        "status": classify_metric(load, load_thresholds)["status"],
        "description": (
            f"{load} (cores: {cores}, warn: {load_thresholds['warning']:.1f}, "
            f"crit: {load_thresholds['critical']:.1f})"
        ),
    }

    # --- Pressure stall metrics ---
    # Each spec is (proc file key, metric key, config key, PSI line, label).
    # cpu reads the ``some`` line (current kernels expose no ``full`` line);
    # memory and io read ``full`` — total stall is the actionable signal.
    pressure_specs = (
        ("cpu", "cpu_pressure", "cpu_pressure", "some", "CPU stall pressure"),
        ("memory", "memory_pressure", "memory_pressure", "full",
         "Memory stall pressure"),
        ("io", "io_pressure", "io_pressure", "full", "I/O stall pressure"),
    )
    for proc_key, metric_key, cfg_key, which, label in pressure_specs:
        if proc_root == "/proc":
            value = _read_proc_pressure(proc_key, which)
        else:
            value = _read_proc_pressure(proc_key, which, proc_root)
        if value is not None:
            metrics[metric_key] = {
                "value": round(value, 2),
                "status": classify_metric(value, cfg[cfg_key])["status"],
                "description": (
                    f"{label} ({which} avg10, {_PSI_BASIS[which]})"
                ),
            }
        else:
            metrics[metric_key] = {
                "value": None,
                "status": "warning",
                "description": (
                    f"/proc/pressure/{proc_key} unavailable "
                    "(non-Linux or kernel missing pressure stall info; "
                    f"requested line: {which} avg10)"
                ),
            }

    # --- Memory usage ---
    mem_info = _get_memory_info(proc_root)
    used_pct = 0.0
    if mem_info["total_mb"] > 0:
        used_pct = (
            (mem_info["total_mb"] - mem_info["available_mb"]) / mem_info["total_mb"]
        ) * 100
    metrics["memory_usage"] = {
        "value": round(used_pct, 1),
        "status": classify_metric(used_pct, cfg["memory_usage"])["status"],
        "description": (
            f"Used: {round(mem_info['total_mb'] - mem_info['available_mb'], 0)} MB / "
            f"{round(mem_info['total_mb'], 0)} MB"
        ),
    }

    # --- Swap usage (gated on current memory pressure) ---
    swap_pct = 0.0
    if mem_info["swap_total_mb"] > 0:
        swap_pct = (
            (mem_info["swap_total_mb"] - mem_info["swap_free_mb"])
            / mem_info["swap_total_mb"]
        ) * 100
    swap_result = _classify_swap_usage(
        swap_pct,
        metrics["memory_usage"]["value"],
        metrics["memory_pressure"]["value"],
        cfg,
    )
    swap_desc = (
        f"Swap used: {round(mem_info['swap_total_mb'] - mem_info['swap_free_mb'], 0)} MB / "
        f"{round(mem_info['swap_total_mb'], 0)} MB; memory usage "
        f"{metrics['memory_usage']['value']}%"
    )
    if swap_result["gated"]:
        swap_desc += (
            " (no current memory pressure — historical accumulation, "
            "not actionable)"
        )
    elif swap_result["escalated"]:
        swap_desc += " (escalated: memory usage is critical)"
    metrics["swap_usage"] = {
        "value": round(swap_pct, 1),
        "status": swap_result["status"],
        "description": swap_desc,
    }

    # --- Process / thread counts (dedicated core-derived blocks) ---
    proc_count, thread_count = _get_process_counts(proc_root)
    metrics["process_count"] = {
        "value": proc_count,
        "status": classify_metric(proc_count, process_thresholds)["status"],
        "description": (
            f"Total processes (threads: {thread_count}; "
            f"warn: {process_thresholds['warning']:.0f}, "
            f"crit: {process_thresholds['critical']:.0f})"
        ),
    }
    metrics["thread_count"] = {
        "value": thread_count,
        "status": classify_metric(thread_count, thread_thresholds)["status"],
        "description": (
            f"Total threads across all processes (cores: {cores}, "
            f"warn: {thread_thresholds['warning']:.0f}, "
            f"crit: {thread_thresholds['critical']:.0f})"
        ),
    }

    # --- Runnable processes ---
    runnable = _get_runnable_count(proc_root)
    metrics["runnable_processes"] = {
        "value": runnable,
        "status": classify_metric(runnable, runnable_thresholds)["status"],
        "description": (
            f"R+D state processes (cores: {cores}, "
            f"warn: {runnable_thresholds['warning']:.0f}, "
            f"crit: {runnable_thresholds['critical']:.0f})"
        ),
    }

    # --- RSS top 10 ---
    rss_top10 = _get_rss_top10(proc_root)
    total_rss = sum(item["total_rss_bytes"] for item in rss_top10)
    metrics["rss_top10"] = {
        "value": total_rss,
        "status": "low",
        "description": (
            f"Total RSS of top-10: {total_rss / (1024 ** 2):.1f} MB"
        ),
    }
    metrics["rss_breakdown"] = {
        "value": rss_top10,
        "status": "low",
        "description": "Top 10 processes by RSS, grouped by name",
    }

    # --- Per-process sustained CPU (pinned-core detection) ---
    per_process = _sample_per_process_cpu(proc_root, cfg)
    metrics["per_process_cpu"] = _build_per_process_cpu_block(per_process, cfg)

    # --- Stale devices ---
    stale = _detect_stale_devices(proc_root=proc_root)
    metrics["zombie_processes"] = {
        "value": stale["zombie_count"],
        "status": classify_metric(
            stale["zombie_count"], cfg["zombie_processes"]
        )["status"],
        "description": (
            f"Zombie processes: {stale['zombie_count']}. "
            + (
                f"Details: {stale['zombie_details']}"
                if stale["zombie_details"]
                else "None detected."
            )
        ),
    }
    metrics["stale_lock_files"] = {
        "value": len(stale["lock_files"]),
        "status": "low",
        "description": (
            f"Stale lock files in /var/lock: {len(stale['lock_files'])} "
            f"(inspected {stale.get('lock_files_inspected', 0)}; kernel-owned, "
            "root-owned, recent and live-PID locks excluded)"
        ),
    }

    for info in metrics.values():
        info["symbol"] = _STATUS_SYMBOLS.get(info["status"], "")

    return metrics
