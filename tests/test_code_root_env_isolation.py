"""Test-isolation guard: an ambient ``IMPLEMENT_CODE_ROOT`` must not leak into tests.

Root cause of WL-0MXWFE4IP003WF8X: a driven child session exports
``IMPLEMENT_CODE_ROOT`` pointing at the SorraAgents delivery repository
(``implement.py`` child-env injection, WL-0MXN5KOS4003B0N6). The ``phase_start``
tests build a throwaway fixture repository and drive ``implement.main``, whose
code-root resolution gives the environment variable precedence over the item's
``## Code Root`` declaration and the working directory. The leaked pointer made
them resolve the real repository and fail with ``Cross-repo refusal ... cannot
resolve the delivery repository (reason=not_a_git_root)``.

The repo-root ``conftest.py`` drops ``IMPLEMENT_CODE_ROOT`` for every test so the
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
    "tests/test_code_root_env_isolation.py"
    "::test_probe_code_root_env_is_absent_in_test_body"
)


def test_probe_code_root_env_is_absent_in_test_body():
    """The conftest autouse fixture must drop any ambient IMPLEMENT_CODE_ROOT."""
    assert "IMPLEMENT_CODE_ROOT" not in os.environ


def test_nested_pytest_drops_an_exported_code_root(tmp_path):
    """A nested pytest started with ``IMPLEMENT_CODE_ROOT`` set must stay hermetic.

    Sets the variable in the child environment (simulating a driven child
    session) and runs only the probe test above. Without the conftest fixture
    the probe fails; with it the nested session exits 0.
    """
    env = dict(os.environ)
    env["IMPLEMENT_CODE_ROOT"] = str(tmp_path / "foreign-code-root")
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
        "nested pytest did not drop the exported IMPLEMENT_CODE_ROOT:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
