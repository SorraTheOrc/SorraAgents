#!/usr/bin/env python3
"""Regression tests: model-session cwd pinning (SA-0MWVZYS4S0006OCN / SA-0MWY02PO9003SA4W, Defect 1).

Verifies that ``_call_pi`` passes the per-audit code root as ``cwd`` to the
``subprocess.Popen`` spawn, so relative Key File / touched-file / FILE SCOPE
manifest paths resolve in the code repository rather than the launch checkout.

All tests run offline.
"""  # noqa: EXE001
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner

ITEM = "SA-0MWVZYS4S0006OCN"


# ===========================================================================
# Helpers
# ===========================================================================


def _valid_stream() -> str:
    """A minimal, valid ``pi --mode json`` response stream."""
    return json.dumps({
        "type": "agent_end",
        "messages": [{"role": "assistant",
                      "content": '{"verdict": "met", "evidence": "all good"}'}],
    })


# ===========================================================================
# AC1 — cwd is set to the per-audit code root when _ACTIVE_AUDIT_ROOT is set
# ===========================================================================


class TestModelSessionCwdActiveRoot:
    def test_call_pi_passes_cwd_to_popen(self):
        """AC1: when ``_ACTIVE_AUDIT_ROOT`` is set, ``cwd`` is passed to
        ``subprocess.Popen`` with the per-audit code root value."""
        code_root = Path("/tmp/test_audit_code_root")
        # Set the global active root as the audit runner does during Phase 1.
        audit_runner._ACTIVE_AUDIT_ROOT = code_root

        process = mock.MagicMock()
        process.communicate.return_value = (_valid_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ) as popen:
            audit_runner._call_pi("prompt", model="test-model")

        popen.assert_called_once()
        call_kwargs = popen.call_args.kwargs
        assert call_kwargs["cwd"] == str(code_root)

    def test_call_pi_passes_launch_root_cwd_when_active_root_none(self):
        """AC1: when ``_ACTIVE_AUDIT_ROOT`` is ``None`` (outside a run),
        ``cwd`` is omitted so ``subprocess.Popen`` inherits the launch cwd."""
        # Ensure _ACTIVE_AUDIT_ROOT is None (the post-run state).
        audit_runner._ACTIVE_AUDIT_ROOT = None

        process = mock.MagicMock()
        process.communicate.return_value = (_valid_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ) as popen:
            audit_runner._call_pi("prompt", model="test-model")

        popen.assert_called_once()
        call_kwargs = popen.call_args.kwargs
        # cwd=None means subprocess.Popen inherits the launch cwd — the
        # historic behaviour retained for direct/unit callers.
        assert call_kwargs["cwd"] is None


# ===========================================================================
# AC2 — cwd is NOT set to _ACTIVE_AUDIT_ROOT when it is None
# ===========================================================================


class TestModelSessionCwdNoneActiveRoot:
    def test_call_pi_omits_cwd_when_active_root_unset(self):
        """AC2: when ``_ACTIVE_AUDIT_ROOT`` is unset, the ``cwd`` argument
        to ``subprocess.Popen`` is ``None``, preserving launch-dir behaviour."""
        audit_runner._ACTIVE_AUDIT_ROOT = None

        process = mock.MagicMock()
        process.communicate.return_value = (_valid_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ) as popen:
            audit_runner._call_pi("prompt", model="test-model")

        call_kwargs = popen.call_args.kwargs
        assert call_kwargs["cwd"] is None
