"""Test-isolation guard: an ambient ``WL_WORKLOG_DIR`` must not leak into tests.

Root cause of SA-0MXP7ITI5002RVVH: a driven child session exports
``WL_WORKLOG_DIR`` pointing at the owning SorraAgents store
(``implement.py`` child-env injection, SA-0MWROFAG800719G4). Fresh-worklog
integration tests create a throwaway store under ``tmp_path`` and drive ``wl``
or skill scripts whose store resolution gives the environment variable
precedence over cwd, so the leaked pointer makes them resolve the SorraAgents
store and fail with ``Work item not found``.

The repo-root ``conftest.py`` drops ``WL_WORKLOG_DIR`` for every test so the
suite is hermetic regardless of the launching session. These tests pin that
behaviour: a nested pytest launched with the variable set must still observe it
absent inside a test body.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_PROBE_NODEID = (
    "tests/test_worklog_dir_env_isolation.py"
    "::test_probe_worklog_dir_env_is_absent_in_test_body"
)


def test_probe_worklog_dir_env_is_absent_in_test_body():
    """The conftest autouse fixture must drop any ambient WL_WORKLOG_DIR."""
    assert "WL_WORKLOG_DIR" not in os.environ


def test_nested_pytest_drops_an_exported_worklog_dir(tmp_path):
    """A nested pytest started with ``WL_WORKLOG_DIR`` set must still be hermetic.

    Sets the variable in the child environment (simulating a driven child
    session) and runs only the probe test above. Without the conftest fixture
    the probe fails; with it the nested session exits 0.
    """
    env = dict(os.environ)
    env["WL_WORKLOG_DIR"] = str(tmp_path / "foreign-worklog-store")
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
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, (
        "nested pytest did not drop the exported WL_WORKLOG_DIR:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
