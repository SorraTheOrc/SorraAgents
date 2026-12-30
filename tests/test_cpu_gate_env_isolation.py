"""Test-isolation guard: the host CPU-availability gate must not stall nested runs.

Root cause (SA-0MY7IRRFX0062ZZY): the full suite's own load keeps host CPU
usage at or above the runner's ``TEST_CPU_THRESHOLD`` (default 80%), so every
nested ``run_tests.py`` invocation inside the suite — in-process
``run_tests.main`` or a subprocess — waits up to ``TEST_CPU_WAIT_TIMEOUT``
(default 1800s) for headroom it is itself helping to consume. A module with
several such tests then blows the suite's ``timeoutPerCommand`` budget
(observed: the finish gate's full suite stopped at 5400s), and a test with a
shorter outer wall clock dies as ``TimeoutExpired`` (the filed
``test_live_repo_mutation_guard.py`` failure).

The repo-root ``conftest.py`` pins ``TEST_CPU_THRESHOLD`` above 100 for every
test — the runner's documented escape hatch, where no host reading can reach
the threshold so the gate returns without sampling. These tests pin that
behaviour: an ambient hostile threshold must still be overridden inside a test
body, and the value must be inherited by the subprocesses a test spawns.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_PROBE_NODEID = (
    "tests/test_cpu_gate_env_isolation.py"
    "::test_probe_cpu_gate_is_disabled_in_test_body"
)


def test_probe_cpu_gate_is_disabled_in_test_body():
    """The conftest autouse fixture must disable the CPU gate for nested runs."""
    threshold = float(os.environ["TEST_CPU_THRESHOLD"])
    assert threshold > 100.0, (
        f"nested runs would gate on host CPU at {threshold}%; the conftest "
        "fixture must pin TEST_CPU_THRESHOLD above 100 (gate disabled)"
    )


def test_nested_pytest_overrides_an_ambient_hostile_threshold():
    """A hostile ambient threshold must not survive into the test session.

    Runs only the probe above in a nested pytest started with
    ``TEST_CPU_THRESHOLD=0`` (every reading at or above the threshold, so a
    nested runner would wait out its whole bound). Without the conftest fixture
    the probe fails; with it the nested session exits 0.
    """
    env = dict(os.environ)
    env["TEST_CPU_THRESHOLD"] = "0"
    env["TEST_CPU_WAIT_TIMEOUT"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # The nested session is read-only; do not arm a second live-repo guard.
    env["LIVE_REPO_GUARD_ACTIVE"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            _PROBE_NODEID,
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
