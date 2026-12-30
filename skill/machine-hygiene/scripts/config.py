
# <!-- REFACTOR-SA-0MWMBFPKY0059F54
# smell: formatting
# severity: low
# description: The file is executable but no shebang is present
# -->
"""
Machine-hygiene config loader.

Reads ~/.pi/agent/skills/machine-hygiene/config.yaml and returns a
normalised dictionary.  Missing keys fall back to the built-in defaults.

Usage
-----
    from config import load_config

    cfg = load_config()
    cpu_warn = cfg['cpu_pressure']['warning']
"""

import os
import sys
from typing import Any

# ---------------------------------------------------------------------------
# Built-in defaults (mirrors config.yaml)
# ---------------------------------------------------------------------------
_DEFAULTS: dict[str, Any] = {
    "cpu_pressure": {
        "low": 0,
        "warning": 70,
        "critical": 85,
    },
    "memory_usage": {
        "low": 0,
        "warning": 80,
        "critical": 95,
    },
    "memory_pressure": {
        "low": 0,
        "warning": 5,
        "critical": 20,
    },
    "io_pressure": {
        "low": 0,
        "warning": 50,
        "critical": 80,
    },
    "load_average": {
        "low": 0,
        "warning_multiplier": 0.7,
        "critical_multiplier": 1.5,
    },
    "zombie_processes": {
        "low": 0,
        "warning": 5,
        "critical": 20,
    },
    "swap_usage": {
        "low": 0,
        "warning": 30,
        "critical": 70,
    },
    "runnable_processes": {
        "low": 0,
        "warning_multiplier": 2.0,
        "critical_multiplier": 4.0,
    },
    # Total process count. Calibrated for multi-agent hosts (each pi/herdr
    # session plus its test/build children adds dozens of processes), so it
    # is deliberately much looser than the runnable_processes scheduler
    # thresholds it used to borrow. Independently overridable per host.
    "process_count": {
        "low": 0,
        "warning_multiplier": 48.0,
        "critical_multiplier": 96.0,
    },
    # Total thread count. Agent hosts are thread-heavy (~100+ threads per pi
    # session), so this gets a larger per-core allowance than process_count.
    # Kept as its own block so it can be tuned independently.
    "thread_count": {
        "low": 0,
        "warning_multiplier": 160.0,
        "critical_multiplier": 320.0,
    },
    # Per-process sustained-CPU detection (SA-0MXN40B020008EDX). Catches a
    # single process pegging one core for minutes even when every
    # machine-aggregate metric is green. ``warn_pct``/``crit_pct`` are the
    # per-process CPU percentages (100 % = one full core) and
    # ``warn_minutes``/``crit_minutes`` the sustained duration each must be
    # held before the finding escalates.
    "per_process_cpu": {
        "warn_pct": 95.0,
        "warn_minutes": 10.0,
        "crit_pct": 99.0,
        "crit_minutes": 30.0,
    },
}


def _config_path() -> str:
    """Return the filesystem path to the config.yaml.

    Resolved relative to this file so the loader works both from the
    installed global skill directory and from a repo worktree.
    """
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")


def _validate_per_process_cpu(cfg: dict[str, Any]) -> None:
    """Validate the ``per_process_cpu`` block of a merged config.

    Raises ``ValueError`` when any threshold is missing, non-numeric, not
    strictly positive, or inconsistent (``crit_pct``/``crit_minutes`` below
    their warning counterparts).
    """
    block = cfg.get("per_process_cpu")
    if not isinstance(block, dict):
        raise ValueError(
            "per_process_cpu must be a mapping of thresholds, got "
            f"{block!r}"
        )
    required = ("warn_pct", "warn_minutes", "crit_pct", "crit_minutes")
    values: dict[str, float] = {}
    for key in required:
        if key not in block:
            raise ValueError(f"per_process_cpu is missing {key}")
        value = block[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"per_process_cpu.{key} must be numeric, got {value!r}"
            )
        value = float(value)
        if value <= 0:
            raise ValueError(
                f"per_process_cpu.{key} must be > 0, got {value}"
            )
        values[key] = value
    if values["crit_pct"] < values["warn_pct"]:
        raise ValueError(
            "per_process_cpu.crit_pct "
            f"({values['crit_pct']}) must be >= warn_pct ({values['warn_pct']})"
        )
    if values["crit_minutes"] < values["warn_minutes"]:
        raise ValueError(
            "per_process_cpu.crit_minutes "
            f"({values['crit_minutes']}) must be >= warn_minutes "
            f"({values['warn_minutes']})"
        )


def load_config() -> dict[str, Any]:
    """Load and return the machine-hygiene configuration.

    Reads *config.yaml* from the skill directory.  Any keys present in the
    file override the built-in defaults; missing keys retain defaults.

    Returns
    -------
    dict
        Merged configuration dictionary.

    Raises
    ------
    ImportError
        When PyYAML is not installed.
    OSError
        When the config file cannot be read.
    ValueError
        When the ``per_process_cpu`` thresholds are missing, non-numeric,
        not strictly positive, or inconsistent with each other.
    """
    # Lazy import to avoid hard dependency at import time
    import yaml

    cfg = {}
    for key, default_val in _DEFAULTS.items():
        cfg[key] = dict(default_val)  # shallow copy

    path = _config_path()
    try:
        with open(path, encoding="utf-8") as fh:
            file_cfg = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        return cfg
    except OSError as exc:
        # If we can't read the file, fall back to defaults and warn
        print(
            f"WARNING: Could not read config file {path}: {exc}",
            file=sys.stderr,
        )
        return cfg

    # Deep-merge file values over defaults
    for key, file_val in file_cfg.items():
        if key not in cfg:
            cfg[key] = {}
        if isinstance(file_val, dict):
            cfg[key].update(file_val)
        else:
            cfg[key] = file_val

    _validate_per_process_cpu(cfg)
    return cfg
