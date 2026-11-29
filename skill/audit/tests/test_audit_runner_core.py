from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.wl_helpers import stateful_wl_side_effect


@pytest.fixture(autouse=True)
def _no_ac_rows():
    """Pin the schema-3 AC-row source to the deterministic no-rows digest.

    The stale-fingerprint gate re-derives under the STORED (v3) schema and
    would otherwise follow the runner's ``wl ac show`` prose fallback with
    an extra ``wl show``, breaking the show-count pin this module asserts.
    Pinning the fetch to ``[]`` keeps the digest/no-extra-show semantics;
    the criterion-aware rows/prose paths are covered in
    ``test_audit_runner_fingerprint_schema3.py``.
    """
    with mock.patch.object(
        audit_runner, "fetch_acceptance_criteria", return_value=[]
    ):
        yield


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic unit tests.

    ``_call_pi`` acquires the real cross-process audit semaphore before
    launching the (mocked) subprocess. Under concurrent audit load the
    semaphore can saturate, making these timing-path unit tests flaky (see
    SA-0MSCDC4750019G9Y, SA-0MSCDC76A007JCJK). Replace it with a
    null-context so the mocked return paths are exercised directly.

    The real semaphore behavior is covered separately by
    ``test_audit_runner_concurrency.py``.
    """
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield

class TestDetectProjectRoot:
    """Tests for _detect_project_root() auto-detection logic (AC1, AC2)."""

    def test_detects_git_root(self):
        """AC1: TARGET_PROJECT_ROOT resolves to git root when CWD is inside a git repo.

        Mocks ``subprocess.run`` to return a successful git toplevel response,
        then asserts the returned Path matches the expected git root.
        """
        with mock.patch.object(audit_runner.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["git", "rev-parse", "--show-toplevel"],
                returncode=0,
                stdout="/home/user/project\n",
                stderr="",
            )
            result = audit_runner._detect_project_root()

            assert result == Path("/home/user/project")
            mock_run.assert_called_once_with(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=True,
            )

    def test_fallback_to_cwd(self):
        """AC2: TARGET_PROJECT_ROOT falls back to Path.cwd() when CWD is outside a git repo.

        Mocks ``subprocess.run`` to raise ``CalledProcessError`` (git not in a
        repo), then asserts the returned Path equals ``Path.cwd()``.
        """
        with mock.patch.object(audit_runner.subprocess, "run") as mock_run:
            mock_run.side_effect = subprocess.CalledProcessError(
                returncode=128,
                cmd=["git", "rev-parse", "--show-toplevel"],
            )
            result = audit_runner._detect_project_root()

            assert result == Path.cwd()
            mock_run.assert_called_once_with(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=True,
            )

    def test_fallback_on_oserror(self):
        """TARGET_PROJECT_ROOT falls back to Path.cwd() when subprocess raises OSError."""
        with mock.patch.object(audit_runner.subprocess, "run") as mock_run:
            mock_run.side_effect = OSError("git not available")
            result = audit_runner._detect_project_root()

            assert result == Path.cwd()
            mock_run.assert_called_once_with(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=True,
            )

class TestDefaultDebugLogPath:
    """Tests for _default_debug_log_path() (SA-0MSBSOAEM0078LAO)."""

    def test_uses_target_project_root(self):
        """Debug log path is outside .worklog/ and outside the repo tree.

        Calls ``_default_debug_log_path`` and asserts the returned path is
        rooted under ``~/.audit_debug/<project>/audit_debug_<id>...`` — never
        under ``TARGET_PROJECT_ROOT/.worklog`` (the 9.5 GB scan trap).
        """
        log_path = audit_runner._default_debug_log_path("TEST-123", "parent")

        assert log_path.name == "audit_debug_TEST-123.jsonl"
        assert ".worklog" not in log_path.parts
        assert str(audit_runner.TARGET_PROJECT_ROOT) not in str(log_path)

    def test_uses_context_in_filename(self):
        """Verify the context parameter is used when constructing the file name."""
        log_path = audit_runner._default_debug_log_path("CHILD-456", "child")
        assert log_path.name == "audit_debug_CHILD-456.jsonl"
        assert ".worklog" not in log_path.parts

    def test_returns_path_object(self):
        """_default_debug_log_path returns a Path instance."""
        result = audit_runner._default_debug_log_path("TEST-1", "parent")
        assert isinstance(result, Path)

class TestCodeQualityUsesTargetProjectRoot:
    """Tests for code quality invocation using TARGET_PROJECT_ROOT (AC4)."""

    def _make_mock_runner(self):
        """Build a mock runner that handles all ``wl`` commands needed by ``cmd_issue``.

        The call sequence expected by ``cmd_issue("TEST-1", ...)`` with
        ``force=True``, ``persist=False``, and empty children is:

        1. ``StatusLifecycle.show`` → ``wl show TEST-1 --json``
        2. ``StatusLifecycle.update_status`` → ``wl update ... --status in_progress ...``
        3. ``_run_wl`` → ``wl show TEST-1 --children --json``
        4. ``StatusLifecycle.update_status`` (in ``finally``) → ``wl update ...``
        """
        mock_runner = mock.MagicMock()

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)

            # StatusLifecycle.show → wl show <id> --json
            if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {"id": "TEST-1", "status": "open"},
                    }),
                    stderr="",
                )

            # StatusLifecycle.update_status → wl update <id> --status ...
            if "update" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"success": True}),
                    stderr="",
                )

            # _run_wl → wl show <id> --children --json
            if "--children" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": "",
                            "status": "in_progress",
                        },
                        "children": [],
                    }),
                    stderr="",
                )

            # Fallback for any unexpected commands
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True}),
                stderr="",
            )

        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def test_code_quality_passed_target_project_root(self):
        """AC4: Code quality invocation passes TARGET_PROJECT_ROOT as project_root.

        Patches ``run_code_quality`` and calls ``cmd_issue`` with a mock runner.
        Asserts that ``run_code_quality`` was called with ``project_root``
        equal to the module's ``TARGET_PROJECT_ROOT`` constant.
        """
        # Mock run_code_quality to capture its arguments
        mock_cq = mock.MagicMock(
            return_value={"success": True, "findings": [], "fixes_applied": 0}
        )

        mock_runner = self._make_mock_runner()

        with mock.patch(
            "code_review.scripts.code_quality.run_code_quality", mock_cq
        ), mock.patch.object(
            # A non-empty scope is required for the scan to run at all: an
            # empty scope is skipped by design (SA-0MUI5ZYO6002W3KD).
            audit_runner, "_git_changed_files", return_value=["src/x.py"]
        ):
            audit_runner.cmd_issue(
                "TEST-1",
                persist=False,
                force=True,  # Skip freshness gate
                runner=mock_runner,
            )

        mock_cq.assert_called_once()
        _args, kwargs = mock_cq.call_args
        assert kwargs["project_root"] == audit_runner.TARGET_PROJECT_ROOT

    def test_code_quality_not_passed_repo_root(self):
        """AC4 (guard): Ensure project_root is NOT the same as REPO_ROOT when they differ.

        When TARGET_PROJECT_ROOT differs from REPO_ROOT (i.e. when the
        audit runner's framework root is not the CWD), the code quality
        call must receive TARGET_PROJECT_ROOT, not REPO_ROOT.

        In the test environment both may be equal (running inside the
        SorraAgents repo), but we verify they are passed correctly.
        """
        mock_cq = mock.MagicMock(
            return_value={"success": True, "findings": [], "fixes_applied": 0}
        )

        mock_runner = self._make_mock_runner()

        with mock.patch(
            "code_review.scripts.code_quality.run_code_quality", mock_cq
        ), mock.patch.object(
            # A non-empty scope is required for the scan to run at all: an
            # empty scope is skipped by design (SA-0MUI5ZYO6002W3KD).
            audit_runner, "_git_changed_files", return_value=["src/x.py"]
        ):
            audit_runner.cmd_issue(
                "TEST-1",
                persist=False,
                force=True,
                runner=mock_runner,
            )

        mock_cq.assert_called_once()
        _args, kwargs = mock_cq.call_args
        assert kwargs["project_root"] == audit_runner.TARGET_PROJECT_ROOT

class TestCallPiEnableTools:
    """Tests for _call_pi() enable_tools parameter (AC1-AC5)."""

    def _make_mock_popen(self, stdout_text: str = "{\"text\": \"test\"}"):
        """Create a mock Popen that returns a process-like object."""
        mock_process = mock.MagicMock()
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        return mock_process

    def test_command_includes_tools_when_enable_tools_true(self):
        """AC1: _call_pi() adds --tools flags when enable_tools=True.

        Mocks ``subprocess.Popen`` and asserts the constructed command
        includes ``--tools read,bash,grep,find,ls --exclude-tools ask_question``
        plus the context-reduction flags ``--no-context-files --no-skills``.
        """
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi("test prompt", model="test-model", enable_tools=True)

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]  # The command list
        assert "--tools" in args
        tools_idx = args.index("--tools")
        assert args[tools_idx + 1] == "read,bash,grep,find,ls"
        assert "--exclude-tools" in args
        exclude_idx = args.index("--exclude-tools")
        assert args[exclude_idx + 1] == "ask_question"
        # Context reduction flags are present in the tool-enabled path
        assert "--no-context-files" in args
        assert "--no-skills" in args
        assert "--no-extensions" in args

    def test_command_unchanged_when_enable_tools_false(self):
        """AC2: _call_pi() does NOT add --tools when enable_tools=False (default)."""
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi("test prompt", model="test-model")

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert "--tools" not in args
        assert "--exclude-tools" not in args
        # Standard flags are present
        assert args[0] == "pi"
        assert args[1] == "-p"
        assert args[2] == "--mode"
        assert args[3] == "json"
        # Context reduction flags are present in the no-tools path
        assert "--no-context-files" in args
        assert "--no-skills" in args
        assert "--no-extensions" in args

    def test_default_enable_tools_is_false(self):
        """AC3: Default value of enable_tools is False (backward compatible)."""
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi("test prompt", model="test-model")

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert "--tools" not in args

    def test_existing_callers_unchanged(self):
        """AC4: Existing callers work without modification (default enable_tools=False).

        Verifies the default command structure matches current behavior,
        including the context-reduction flags every call now carries.
        """
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            # Call with the same signature as existing callers use
            audit_runner._call_pi("test prompt", model="test-model", pi_bin="pi")

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert args == [
            "pi", "-p", "--mode", "json", "--model", "test-model",
            "test prompt", "--no-context-files", "--no-skills",
            "--no-extensions",
        ]

    def test_context_reduction_flags_present_in_both_tool_modes(self):
        """SA-0MSISKM8F004NW1U AC1: --no-context-files --no-skills in both modes.

        Asserts the context-reduction flags are part of the constructed pi
        command for both enable_tools=True and enable_tools=False paths.
        """
        mock_process = self._make_mock_popen()

        for enable_tools in (False, True):
            with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
                audit_runner._call_pi(
                    "test prompt", model="test-model", enable_tools=enable_tools
                )
            mock_popen.assert_called_once()
            args = mock_popen.call_args[0][0]
            assert "--no-context-files" in args
            assert "--no-skills" in args
            assert "--no-extensions" in args
            # Flags come after the prompt, before/around the tools block
            assert args.index("--no-context-files") < args.index("--no-skills")
            assert args.index("--no-skills") < args.index("--no-extensions")
            if enable_tools:
                assert "--tools" in args
            else:
                assert "--tools" not in args

    def test_timeout_handling_unchanged(self):
        """AC5: Timeout handling remains unchanged when enable_tools=True."""
        mock_process = mock.MagicMock()
        # First communicate() raises TimeoutExpired, second returns normally
        timeout_error = subprocess.TimeoutExpired(cmd="pi", timeout=10, output="", stderr="")
        mock_process.communicate.side_effect = [timeout_error, ("", "")]

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model", enable_tools=True)

        assert result.get("_timeout") is True
        assert result.get("verdict") == "unmet"
        assert "timed out" in result.get("evidence", "")


class TestCallPiFailureEvidenceNamesPhase:
    """AC4 (SA-0MT6EZUS9004FJ9T): failure evidence names the phase that timed out.

    When a pi call fails (full timeout, stall, concurrency-limit, or provider
    error), the evidence string must name the phase (parent/child/Phase 2) so
    the audit report is unambiguous about which phase failed, instead of a
    bare "Manual audit required." with no phase.
    """

    def _make_timeout_process(self, timeout_value):
        """Process whose communicate raises TimeoutExpired with the given timeout."""
        mock_process = mock.MagicMock()
        timeout_error = subprocess.TimeoutExpired(
            cmd="pi", timeout=timeout_value, output="", stderr=""
        )
        mock_process.communicate.side_effect = [timeout_error, ("", "")]
        return mock_process

    def test_full_timeout_evidence_names_parent_phase(self):
        """A Phase-1 parent call that hits the full budget names the parent phase."""
        mock_process = self._make_timeout_process(audit_runner.CALL_PI_TIMEOUT)
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context="parent"
            )
        assert result.get("_timeout") is True
        assert "parent" in result.get("evidence", "")
        assert "Manual audit required" in result.get("evidence", "")

    def test_stall_evidence_names_parent_phase(self):
        """A stalled Phase-1 parent call names the parent phase in stall evidence."""
        mock_process = self._make_timeout_process(audit_runner._STALL_TIMEOUT_DEFAULT)
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context="parent"
            )
        assert result.get("_timeout") is True
        assert "stalled" in result.get("evidence", "")
        assert "parent" in result.get("evidence", "")

    def test_full_timeout_evidence_names_phase2_phase(self):
        """A Phase-2 deep-analysis timeout names the phase in human-readable form."""
        mock_process = self._make_timeout_process(audit_runner.CALL_PI_TIMEOUT)
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context="phase2_deep"
            )
        assert "Phase 2 deep analysis" in result.get("evidence", "")

    def test_full_timeout_evidence_names_child_phase(self):
        """A child screening timeout names the human-readable child phase."""
        mock_process = self._make_timeout_process(audit_runner.CALL_PI_TIMEOUT)
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context="child:SA-123"
            )
        assert "Phase 1 child screening (SA-123)" in result.get("evidence", "")

    def test_concurrency_limit_evidence_names_phase(self):
        """A concurrency-limit fallback names the phase that could not launch."""
        def _raise_busy(issue_id="", priority=None, max_concurrency=None):
            raise TimeoutError("semaphore 'audit' busy: no slot free within 300.0s")
        with mock.patch.object(
            audit_runner, "_acquire_audit_slot", side_effect=_raise_busy
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context="phase2_batch"
            )
        assert result.get("_concurrency_timeout") is True
        assert "Phase 2 batched deep analysis" in result.get("evidence", "")
        assert "Audit concurrency limit reached" in result.get("evidence", "")

    def test_provider_error_evidence_names_phase(self):
        """A provider-error fallback names the phase that failed."""
        mock_process = mock.MagicMock()
        provider_error_stream = json.dumps({
            "type": "agent_end",
            "messages": [{
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "boom",
            }],
        })
        mock_process.communicate.return_value = (provider_error_stream, "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context="phase2_child"
            )
        assert result.get("_provider_error") is True
        assert "Phase 2 child deep analysis" in result.get("evidence", "")
        assert "Pi provider error" in result.get("evidence", "")

    def test_unknown_context_does_not_break_evidence(self):
        """An empty context still yields a usable timeout evidence string."""
        mock_process = self._make_timeout_process(audit_runner.CALL_PI_TIMEOUT)
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", context=""
            )
        assert result.get("_timeout") is True
        assert "Manual audit required" in result.get("evidence", "")


class TestCallPiSessionId:
    """Tests for _call_pi() --session-id construction (SA-0MSNYMKV7005P0H9)."""

    def _make_mock_popen(self, stdout_text: str = "{\"text\": \"test\"}"):
        """Create a mock Popen that returns a process-like object."""
        mock_process = mock.MagicMock()
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        return mock_process

    def test_session_id_added_when_issue_id_given(self):
        """AC1: _call_pi() adds --session-id when issue_id is supplied.

        The session-id must start with ``audit-`` and contain the issue id
        and the phase context.
        """
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi(
                "test prompt", model="test-model",
                issue_id="SA-0MSNYMKV7005P0H9", context="phase2_deep",
            )

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert "--session-id" in args
        idx = args.index("--session-id")
        session_id = args[idx + 1]
        assert session_id.startswith("audit-SA-0MSNYMKV7005P0H9-phase2_deep-")
        # 8 hex chars UUID suffix
        suffix = session_id.rsplit("-", 1)[1]
        assert len(suffix) == 8
        int(suffix, 16)

    def test_session_id_absent_when_issue_id_empty(self):
        """Existing callers (no issue_id) do not get --session-id."""
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi("test prompt", model="test-model")

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert "--session-id" not in args

    def test_session_id_sanitizes_colons_in_context(self):
        """AC3: colons in context are replaced with underscores.

        ``assertValidSessionId`` rejects ``:``, so ``child:SA-XXX`` must
        become ``child_SA-XXX``.
        """
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi(
                "test prompt", model="test-model",
                issue_id="SA-0MSNYMKV7005P0H9", context="child:SA-XXX",
            )

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert "--session-id" in args
        idx = args.index("--session-id")
        session_id = args[idx + 1]
        assert "child_SA-XXX" in session_id
        assert ":" not in session_id
        # assertValidSessionId regex: alphanumeric, -, _, . only
        assert re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", session_id)

    def test_session_id_fresh_uuid_per_invocation(self):
        """AC1: each invocation gets its own unique UUID suffix."""
        mock_process = self._make_mock_popen()

        session_ids = []
        for _ in range(3):
            with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
                audit_runner._call_pi(
                    "test prompt", model="test-model",
                    issue_id="SA-0MSNYMKV7005P0H9", context="phase2_deep",
                )
            args = mock_popen.call_args[0][0]
            assert "--session-id" in args
            idx = args.index("--session-id")
            session_ids.append(args[idx + 1])

        assert len(set(session_ids)) == 3

    def test_session_id_does_not_break_context_reduction_flags(self):
        """AC4: --no-context-files --no-skills remain in the command."""
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process) as mock_popen:
            audit_runner._call_pi(
                "test prompt", model="test-model",
                issue_id="SA-0MSNYMKV7005P0H9", context="phase2_deep",
                enable_tools=True,
            )

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert "--no-context-files" in args
        assert "--no-skills" in args
        assert "--no-extensions" in args
        assert "--tools" in args


class TestCallPiAndMaybeLogSessionId:
    """Tests for _call_pi_and_maybe_log() forwarding issue_id/context."""

    def test_forwards_issue_id_and_context_to_call_pi(self):
        """issue_id and context are forwarded to _call_pi()."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call_pi:
            mock_call_pi.return_value = {"verdict": "met", "evidence": "ok"}
            audit_runner._call_pi_and_maybe_log(
                "SA-0MSNYMKV7005P0H9", "phase2_deep", "test prompt",
                model="test-model",
            )

        mock_call_pi.assert_called_once()
        _args, kwargs = mock_call_pi.call_args
        assert kwargs.get("issue_id") == "SA-0MSNYMKV7005P0H9"
        assert kwargs.get("context") == "phase2_deep"


class TestBuildSessionIdProjectDedup:
    """Tests for project-level session-id deduplication (SA-0MSNYWMJJ002CIJ7)."""

    def test_project_audit_dedupe_context(self):
        """AC4: project-level audits use ``audit-project-{uuid8}`` not
        ``audit-project-project-{uuid8}``."""
        sid = audit_runner._build_session_id("project", "project")
        assert sid.startswith("audit-project-")
        # Must have exactly the pattern audit-project-{8-hex-uuid}
        parts = sid.split("-")
        assert parts[0] == "audit"
        assert parts[1] == "project"
        # Last part is the 8-char UUID
        suffix = parts[2]
        assert len(suffix) == 8
        int(suffix, 16)

    def test_non_project_audit_uses_full_format(self):
        """Non-project audits keep the standard format."""
        sid = audit_runner._build_session_id("SA-0XXX", "phase2_deep")
        assert sid.startswith("audit-SA-0XXX-phase2_deep-")
        suffix = sid.rsplit("-", 1)[1]
        assert len(suffix) == 8
        int(suffix, 16)


class TestGetPiSessionDir:
    """Tests for _get_pi_session_dir() (SA-0MSNYWMJJ002CIJ7)."""

    def test_default_returns_user_home(self):
        """Default path is ~/.pi/agent/sessions/."""
        with mock.patch.dict(os.environ, {}, clear=True):
            result = audit_runner._get_pi_session_dir()
        assert result == os.path.join(
            os.path.expanduser("~"), ".pi", "agent", "sessions"
        )

    def test_env_var_override(self):
        """PI_CODING_AGENT_SESSION_DIR overrides the path."""
        with mock.patch.dict(
            os.environ,
            {audit_runner.ENV_PI_SESSION_DIR: "/custom/sessions"},
        ):
            result = audit_runner._get_pi_session_dir()
        assert result == "/custom/sessions"


class TestPruneAuditSessions:
    """Tests for _prune_audit_sessions() (SA-0MSNYWMJJ002CIJ7)."""

    def _make_fake_dir(self, tmp_path):
        """Create a fake session directory with test files."""
        session_dir = tmp_path / "sessions"
        session_dir.mkdir()
        return session_dir

    def test_prunes_stale_audit_files(self, tmp_path):
        """Stale audit-* files are removed."""
        session_dir = self._make_fake_dir(tmp_path)
        # Create a file with old mtime (200 days ago)
        old_file = session_dir / "audit-SA-XXX-phase2-abcdef12"
        old_file.write_text("old session data")
        old_time = time.time() - (200 * 86400)
        os.utime(old_file, (old_time, old_time))

        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, freed = audit_runner._prune_audit_sessions(112)

        assert count == 1
        assert freed > 0
        assert not old_file.exists()

    def test_prunes_stale_timestamped_audit_files_recursively(self, tmp_path):
        """Pi stores ``<timestamp>_<session-id>.jsonl`` in per-cwd subfolders;
        stale audit sessions there are pruned recursively (AC5)."""
        session_dir = self._make_fake_dir(tmp_path)
        cwd_subdir = session_dir / "--home-user-projects-repo--"
        cwd_subdir.mkdir()
        session_file = cwd_subdir / (
            "2026-01-01T10-00-00-000Z_audit-SA-XXX-phase2-abcdef12.jsonl"
        )
        session_file.write_text("old session data")
        old_time = time.time() - (200 * 86400)
        os.utime(session_file, (old_time, old_time))

        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, freed = audit_runner._prune_audit_sessions(112)

        assert count == 1
        assert freed > 0
        assert not session_file.exists()

    def test_preserves_recent_audit_files(self, tmp_path):
        """Recent audit-* files are NOT removed."""
        session_dir = self._make_fake_dir(tmp_path)
        recent_file = session_dir / "audit-SA-XXX-phase2-fedcba98"
        recent_file.write_text("recent session data")
        # mtime is 30 days ago
        recent_time = time.time() - (30 * 86400)
        os.utime(recent_file, (recent_time, recent_time))

        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, _ = audit_runner._prune_audit_sessions(112)

        assert count == 0
        assert recent_file.exists()

    def test_does_not_touch_non_audit_files(self, tmp_path):
        """Non-audit-* files are never removed."""
        session_dir = self._make_fake_dir(tmp_path)
        # Create a non-audit file with old mtime
        other_file = session_dir / "legacy-SA-XXX-run-00112233"
        other_file.write_text("legacy session")
        old_time = time.time() - (200 * 86400)
        os.utime(other_file, (old_time, old_time))

        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, _ = audit_runner._prune_audit_sessions(112)

        assert count == 0
        assert other_file.exists()

    def test_does_not_touch_non_audit_timestamped_files(self, tmp_path):
        """Timestamped non-audit sessions (e.g. herdr/legacy) are preserved."""
        session_dir = self._make_fake_dir(tmp_path)
        cwd_subdir = session_dir / "--home-user-projects-repo--"
        cwd_subdir.mkdir()
        other_file = cwd_subdir / (
            "2026-01-01T10-00-00-000Z_legacy-SA-XXX-run-00112233.jsonl"
        )
        other_file.write_text("legacy session")
        old_time = time.time() - (200 * 86400)
        os.utime(other_file, (old_time, old_time))

        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, _ = audit_runner._prune_audit_sessions(112)

        assert count == 0
        assert other_file.exists()

    def test_session_dir_override_on_non_audit_prefix(self, tmp_path):
        """A timestamped herdr session is left alone (conservative scope)."""
        session_dir = self._make_fake_dir(tmp_path)
        other_file = session_dir / (
            "2026-01-01T10-00-00-000Z_herdr-123-456.jsonl"
        )
        other_file.write_text("herdr session")
        old_time = time.time() - (200 * 86400)
        os.utime(other_file, (old_time, old_time))

        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, _ = audit_runner._prune_audit_sessions(112)

        assert count == 0
        assert other_file.exists()

    def test_explicit_session_dir_argument(self, tmp_path):
        """The optional session_dir argument overrides _get_pi_session_dir."""
        session_dir = self._make_fake_dir(tmp_path)
        old_file = session_dir / (
            "2026-01-01T10-00-00-000Z_audit-project-abcdef12.jsonl"
        )
        old_file.write_text("old")
        old_time = time.time() - (200 * 86400)
        os.utime(old_file, (old_time, old_time))

        count, _ = audit_runner._prune_audit_sessions(112, session_dir=str(session_dir))
        assert count == 1
        assert not old_file.exists()

    def test_empty_dir_returns_zeros(self, tmp_path):
        """Empty directory returns (0, 0)."""
        session_dir = self._make_fake_dir(tmp_path)
        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value=str(session_dir)):
            count, freed = audit_runner._prune_audit_sessions(112)
        assert count == 0
        assert freed == 0

    def test_nonexistent_dir_returns_zeros(self):
        """Non-existent directory returns (0, 0) without raising."""
        with mock.patch.object(audit_runner, "_get_pi_session_dir", return_value="/nonexistent/path"):
            count, freed = audit_runner._prune_audit_sessions(112)
        assert count == 0
        assert freed == 0

    def test_name_matcher_accepts_only_audit_sessions(self):
        """_is_audit_session_filename matches only audit session ids."""
        assert audit_runner._is_audit_session_filename(
            "2026-01-01T10-00-00-000Z_audit-SA-XXX-parent-abcdef12.jsonl"
        )
        assert audit_runner._is_audit_session_filename(
            "audit-project-abcdef12.jsonl"
        )
        assert not audit_runner._is_audit_session_filename(
            "2026-01-01T10-00-00-000Z_herdr-123-456.jsonl"
        )
        assert not audit_runner._is_audit_session_filename(
            "2026-01-01T10-00-00-000Z_legacy-SA-XXX-run-abcdef12.jsonl"
        )
        assert not audit_runner._is_audit_session_filename("random.jsonl")


class TestResolveSessionRetentionDays:
    """Tests for _resolve_session_retention_days() (SA-0MSNYWMJJ002CIJ7)."""

    def test_cli_flag_wins(self):
        """CLI --session-retention-days overrides env var and default."""
        args = mock.MagicMock()
        args.session_retention_days = 30
        with mock.patch.dict(os.environ, {audit_runner.ENV_SESSION_RETENTION_DAYS: "60"}):
            result = audit_runner._resolve_session_retention_days(args)
        assert result == 30

    def test_env_var_used_when_no_flag(self):
        """AUDIT_SESSION_RETENTION_DAYS env var is used when no CLI flag."""
        args = mock.MagicMock()
        args.session_retention_days = None
        with mock.patch.dict(os.environ, {audit_runner.ENV_SESSION_RETENTION_DAYS: "90"}):
            result = audit_runner._resolve_session_retention_days(args)
        assert result == 90

    def test_default_when_nothing_set(self):
        """Default retention when no flag or env var."""
        args = mock.MagicMock()
        args.session_retention_days = None
        with mock.patch.dict(os.environ, {}, clear=True):
            result = audit_runner._resolve_session_retention_days(args)
        assert result == audit_runner.DEFAULT_SESSION_RETENTION_DAYS

    def test_invalid_env_var_uses_default(self):
        """Invalid env var value falls through to default."""
        args = mock.MagicMock()
        args.session_retention_days = None
        with mock.patch.dict(os.environ, {audit_runner.ENV_SESSION_RETENTION_DAYS: "not-a-number"}):
            result = audit_runner._resolve_session_retention_days(args)
        assert result == audit_runner.DEFAULT_SESSION_RETENTION_DAYS


class TestFormatBytes:
    """Tests for _format_bytes() (SA-0MSNYWMJJ002CIJ7)."""

    def test_bytes(self):
        assert audit_runner._format_bytes(512) == "512B"

    def test_kilobytes(self):
        assert audit_runner._format_bytes(1024 * 5) == "5KB"

    def test_megabytes(self):
        assert audit_runner._format_bytes(1024 * 1024 * 2) == "2MB"


class TestRunSessionCleanup:
    """Tests for _run_session_cleanup() (SA-0MSNYWMJJ002CIJ7)."""

    def test_calls_prune_with_resolved_retention(self):
        """The resolved retention period is forwarded to the prune helper."""
        args = mock.MagicMock()
        args.session_retention_days = 42
        with mock.patch.object(
            audit_runner, "_prune_audit_sessions", return_value=(0, 0)
        ) as mock_prune:
            audit_runner._run_session_cleanup(args)
        mock_prune.assert_called_once_with(42)

    def test_calls_prune_with_env_retention(self):
        """The env-var retention applies when no CLI flag is given."""
        args = mock.MagicMock()
        args.session_retention_days = None
        with mock.patch.dict(
            os.environ, {audit_runner.ENV_SESSION_RETENTION_DAYS: "21"}
        ), mock.patch.object(
            audit_runner, "_prune_audit_sessions", return_value=(0, 0)
        ) as mock_prune:
            audit_runner._run_session_cleanup(args)
        mock_prune.assert_called_once_with(21)

    def test_logs_pruned_count(self, capsys):
        """The pruned count and reclaimed space are reported on stderr."""
        args = mock.MagicMock()
        args.session_retention_days = 112
        with mock.patch.object(
            audit_runner, "_prune_audit_sessions", return_value=(3, 2048)
        ):
            audit_runner._run_session_cleanup(args)
        captured = capsys.readouterr()
        assert "pruned 3 audit session(s)" in captured.err
        assert "2KB" in captured.err

    def test_silent_when_nothing_pruned(self, capsys):
        """No log line when the prune removes nothing."""
        args = mock.MagicMock()
        args.session_retention_days = 112
        with mock.patch.object(
            audit_runner, "_prune_audit_sessions", return_value=(0, 0)
        ):
            audit_runner._run_session_cleanup(args)
        captured = capsys.readouterr()
        assert "pruned" not in captured.err


class TestSessionCliFlags:
    """Parser/CLI wiring for session retention + session dir
    (SA-0MSNYWMJJ002CIJ7)."""

    def test_issue_subcommand_accepts_flags(self):
        args = audit_runner.build_parser().parse_args(
            ["issue", "SA-X", "--session-retention-days", "7",
             "--session-dir", "/tmp/sessions"]
        )
        assert args.session_retention_days == 7
        assert args.session_dir == "/tmp/sessions"

    def test_project_subcommand_accepts_flags(self):
        args = audit_runner.build_parser().parse_args(
            ["project", "--session-retention-days", "14",
             "--session-dir", "/tmp/sessions"]
        )
        assert args.session_retention_days == 14
        assert args.session_dir == "/tmp/sessions"

    def test_defaults_are_none(self):
        args = audit_runner.build_parser().parse_args(["issue", "SA-X"])
        assert args.session_retention_days is None
        assert args.session_dir is None

    def test_main_sets_session_dir_env_var(self):
        """--session-dir is exported so spawned pi subprocesses save there."""
        env_before = os.environ.get(audit_runner.ENV_PI_SESSION_DIR)
        try:
            with (
                mock.patch.object(audit_runner, "cmd_issue"),
                mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
                mock.patch.object(audit_runner, "_acquire_host_audit_slot"),
                mock.patch.object(audit_runner, "_release_host_audit_slot"),
                mock.patch.object(audit_runner, "_warn_on_orphaned_audits"),
                mock.patch.object(
                    audit_runner, "_prune_audit_sessions", return_value=(0, 0)
                ),
            ):
                audit_runner.main(
                    ["issue", "SA-X", "--do-not-persist",
                     "--session-dir", "/tmp/custom-sessions"]
                )
            assert (
                os.environ.get(audit_runner.ENV_PI_SESSION_DIR)
                == "/tmp/custom-sessions"
            )
        finally:
            if env_before is None:
                os.environ.pop(audit_runner.ENV_PI_SESSION_DIR, None)
            else:
                os.environ[audit_runner.ENV_PI_SESSION_DIR] = env_before


class TestCallPiAndMaybeLogEnableTools:
    """Tests for _call_pi_and_maybe_log() forwarding enable_tools (AC1-AC3)."""

    def _make_mock_popen(self, stdout_text: str = "{\"text\": \"test\"}"):
        """Create a mock Popen that returns a process-like object."""
        mock_process = mock.MagicMock()
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        return mock_process

    def test_forwards_enable_tools_true_to_call_pi(self):
        """AC1: enable_tools=True is forwarded to _call_pi().

        Mocks _call_pi and asserts it was called with enable_tools=True.
        """
        with mock.patch.object(audit_runner, "_call_pi") as mock_call_pi:
            mock_call_pi.return_value = {"verdict": "met", "evidence": "ok"}

            audit_runner._call_pi_and_maybe_log(
                "TEST-1", "phase2", "test prompt",
                model="test-model", enable_tools=True,
            )

        mock_call_pi.assert_called_once()
        _args, kwargs = mock_call_pi.call_args
        assert kwargs.get("enable_tools") is True

    def test_forwards_enable_tools_false_to_call_pi(self):
        """AC2: enable_tools=False is forwarded to _call_pi()."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call_pi:
            mock_call_pi.return_value = {"verdict": "met", "evidence": "ok"}

            audit_runner._call_pi_and_maybe_log(
                "TEST-1", "phase2", "test prompt",
                model="test-model", enable_tools=False,
            )

        mock_call_pi.assert_called_once()
        _args, kwargs = mock_call_pi.call_args
        assert kwargs.get("enable_tools") is False

    def test_default_enable_tools_is_false(self):
        """AC3: Default enable_tools is False (backward compatible).

        Existing callers that don't pass enable_tools should get the default.
        """
        with mock.patch.object(audit_runner, "_call_pi") as mock_call_pi:
            mock_call_pi.return_value = {"verdict": "met", "evidence": "ok"}

            # Call with same signature as existing callers
            audit_runner._call_pi_and_maybe_log(
                "TEST-1", "phase2", "test prompt",
                model="test-model",
            )

        mock_call_pi.assert_called_once()
        _args, kwargs = mock_call_pi.call_args
        assert kwargs.get("enable_tools") is False

    def test_existing_callers_unchanged(self):
        """AC3 (guard): Existing callers work without modification."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call_pi:
            mock_call_pi.return_value = {"verdict": "met", "evidence": "ok"}

            # Call with same signature as current callers use
            audit_runner._call_pi_and_maybe_log(
                "TEST-1", "phase2", "test prompt",
                model="test-model", pi_bin="pi",
            )

        mock_call_pi.assert_called_once()
        _args, kwargs = mock_call_pi.call_args
        # ensure enable_tools is False by default
        assert kwargs.get("enable_tools") is False
        # Original parameters are still forwarded
        assert kwargs.get("model") == "test-model"
        assert kwargs.get("pi_bin") == "pi"

class TestEffectiveTimeoutResolution:
    """Tests for effective timeout resolution (--timeout flag vs env var)."""

    def test_cli_flag_wins_over_env_var(self):
        """The --timeout CLI flag takes precedence over AUDIT_PI_TIMEOUT."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PI_TIMEOUT_ENV: "3600"},
            clear=False,
        ):
            assert audit_runner._resolve_effective_timeout(900) == 900

    def test_env_var_used_when_no_cli_flag(self):
        """AUDIT_PI_TIMEOUT is used when --timeout is not passed."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PI_TIMEOUT_ENV: "3600"},
            clear=False,
        ):
            assert audit_runner._resolve_effective_timeout(None) == 3600

    def test_none_when_no_flag_and_no_env(self):
        """Returns None (CALL_PI_TIMEOUT default) when neither is set."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {},
            clear=True,
        ):
            assert audit_runner._resolve_effective_timeout(None) is None

    def test_invalid_env_value_falls_back_to_none(self):
        """An invalid AUDIT_PI_TIMEOUT value falls back to the default."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PI_TIMEOUT_ENV: "not-a-number"},
            clear=False,
        ):
            assert audit_runner._resolve_effective_timeout(None) is None

    def test_env_var_constant_defined(self):
        """The AUDIT_PI_TIMEOUT env var constant is defined."""
        assert audit_runner.AUDIT_PI_TIMEOUT_ENV == "AUDIT_PI_TIMEOUT"

    def test_main_resolves_env_var_timeout(self):
        """main() resolves the effective timeout from env var and passes it through."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "cmd_project") as mock_project,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
            mock.patch.dict(
                audit_runner.os.environ,
                {audit_runner.AUDIT_PI_TIMEOUT_ENV: "3600"},
                clear=False,
            ),
        ):
            rc = audit_runner.main(["issue", "SA-123", "--do-not-persist"])
            assert rc == mock_cmd.return_value
            _args, kwargs = mock_cmd.call_args
            assert kwargs["timeout"] == 3600

            rc = audit_runner.main(["project"])
            assert rc == mock_project.return_value
            _args, kwargs = mock_project.call_args
            assert kwargs["timeout"] == 3600

    def test_main_uses_cli_flag_over_env_var(self):
        """main() prefers the CLI --timeout flag over the env var."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "cmd_project") as mock_project,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
            mock.patch.dict(
                audit_runner.os.environ,
                {audit_runner.AUDIT_PI_TIMEOUT_ENV: "3600"},
                clear=False,
            ),
        ):
            audit_runner.main(["issue", "SA-123", "--do-not-persist", "--timeout", "7200"])
            _args, kwargs = mock_cmd.call_args
            assert kwargs["timeout"] == 7200

            audit_runner.main(["project", "--timeout", "7200"])
            _args, kwargs = mock_project.call_args
            assert kwargs["timeout"] == 7200

class TestCallPiTimingInstrumentation:
    """Tests for elapsed-time instrumentation in _call_pi (AC1).

    Every return path of ``_call_pi`` (success, timeout, provider error,
    empty output) must attach a non-negative ``elapsed_seconds`` value
    measured with ``time.monotonic``.
    """

    def _make_mock_popen(self, stdout_text: str = '{"text": "test"}'):
        """Create a mock Popen that returns a process-like object."""
        mock_process = mock.MagicMock()
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        return mock_process

    def test_elapsed_seconds_attached_on_success(self):
        """AC1: _call_pi attaches elapsed_seconds on a successful call."""
        mock_process = self._make_mock_popen()

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")

        assert "elapsed_seconds" in result
        assert isinstance(result["elapsed_seconds"], float)
        assert result["elapsed_seconds"] >= 0

    def test_elapsed_seconds_attached_on_timeout(self):
        """AC1: elapsed_seconds is attached on the timeout return path."""
        mock_process = mock.MagicMock()
        timeout_error = subprocess.TimeoutExpired(cmd="pi", timeout=10, output="", stderr="")
        mock_process.communicate.side_effect = [timeout_error, ("", "")]

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")

        assert result.get("_timeout") is True
        assert "elapsed_seconds" in result
        assert result["elapsed_seconds"] >= 0

    def test_elapsed_seconds_attached_on_provider_error(self):
        """AC1: elapsed_seconds is attached on the provider-error return path."""
        provider_error_stream = json.dumps({
            "type": "agent_end",
            "messages": [{"role": "assistant", "stopReason": "error", "errorMessage": "boom"}],
        })
        mock_process = self._make_mock_popen(stdout_text=provider_error_stream)

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")

        assert result.get("_provider_error") is True
        assert "elapsed_seconds" in result
        assert result["elapsed_seconds"] >= 0

    def test_elapsed_seconds_attached_on_empty_output(self):
        """AC1: elapsed_seconds is attached even when the output is empty."""
        mock_process = self._make_mock_popen(stdout_text="")

        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")

        assert "elapsed_seconds" in result
        assert result["elapsed_seconds"] >= 0

class TestCallPiAndMaybeLogTiming:
    """Tests for per-call timing emission in _call_pi_and_maybe_log (AC2/AC3)."""

    def test_timing_line_emitted_to_stderr(self, capsys):
        """AC2: a timing line with issue id, context, and elapsed seconds goes to stderr."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 12.34,
            }
            audit_runner._call_pi_and_maybe_log("SA-123", "phase2_deep", "prompt")

        captured = capsys.readouterr()
        assert "SA-123" in captured.err
        assert "phase2_deep" in captured.err
        assert "12.34" in captured.err

    def test_timing_line_emitted_without_debug_log(self, capsys):
        """AC2: the timing line is emitted even when no debug_log is configured."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 1.25,
            }
            audit_runner._call_pi_and_maybe_log("SA-123", "parent", "prompt")

        captured = capsys.readouterr()
        assert "timing" in captured.err.lower()
        assert "parent" in captured.err
        assert "1.25" in captured.err

    def test_debug_log_entry_includes_elapsed(self, tmp_path):
        """AC3: debug-log entry includes elapsed_seconds alongside issue_id and context."""
        log = tmp_path / "debug.jsonl"
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "unmet",
                "evidence": "",
                "raw_stdout": "raw",
                "raw_stderr": "",
                "elapsed_seconds": 5.5,
            }
            audit_runner._call_pi_and_maybe_log(
                "SA-123", "phase2_child:0", "prompt", debug_log=str(log),
            )

        lines = log.read_text().strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["issue_id"] == "SA-123"
        assert entry["context"] == "phase2_child:0"
        assert entry["elapsed_seconds"] == 5.5

class TestCallPiAcCountTiming:
    """F3-AC1/AC2/AC3/AC4: per-AC latency breakdown on the timing line.

    Phase-2 call sites pass an AC count so the ``Per-call timing:`` line
    surfaces ``ac_count`` and ``avg_ac_elapsed_seconds``; non-phase-2
    contexts (or no count supplied) keep the existing format byte-for-byte;
    a 0/missing count never divides by zero (LP-0MSQ32WM5000NCB7 F4).
    """

    def test_phase2_context_emits_ac_count_and_avg(self, capsys):
        """AC1: ac_count=N and avg_ac_elapsed_seconds appear on the timing line."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 12.0,
            }
            audit_runner._call_pi_and_maybe_log(
                "SA-123", "phase2_deep", "prompt", ac_count=2,
            )
        captured = capsys.readouterr()
        assert "ac_count=2" in captured.err
        assert "avg_ac_elapsed_seconds=6.00" in captured.err  # 12.0 / 2

    def test_non_phase2_context_keeps_legacy_format(self, capsys):
        """AC2: no ac_count supplied -> byte-identical legacy timing line."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 3.5,
            }
            audit_runner._call_pi_and_maybe_log("SA-123", "parent", "prompt")
        captured = capsys.readouterr()
        assert "ac_count" not in captured.err
        assert "avg_ac_elapsed_seconds" not in captured.err
        assert "elapsed_seconds=3.50" in captured.err

    def test_zero_ac_count_no_division_by_zero(self, capsys):
        """AC3: ac_count=0 never divides by zero; the avg field is omitted."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 4.0,
            }
            audit_runner._call_pi_and_maybe_log(
                "SA-123", "phase2_batch", "prompt", ac_count=0,
            )
        captured = capsys.readouterr()
        assert "ac_count=0" in captured.err
        assert "avg_ac_elapsed_seconds" not in captured.err

    def test_missing_ac_count_keeps_legacy_format(self, capsys):
        """AC2/AC3: ac_count omitted (None) -> legacy format, no crash."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 2.25,
            }
            audit_runner._call_pi_and_maybe_log("SA-123", "phase1", "prompt")
        captured = capsys.readouterr()
        assert "ac_count" not in captured.err
        assert "avg_ac_elapsed_seconds" not in captured.err

    def test_debug_log_entry_unchanged_by_ac_count(self, tmp_path):
        """AC4: debug-log entry fields are unaffected by the timing extension."""
        log = tmp_path / "debug.jsonl"
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "unmet", "evidence": "", "raw_stdout": "raw",
                "elapsed_seconds": 5.5,
            }
            audit_runner._call_pi_and_maybe_log(
                "SA-123", "phase2_deep", "prompt", debug_log=str(log), ac_count=3,
            )
        lines = log.read_text().strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["issue_id"] == "SA-123"
        assert entry["context"] == "phase2_deep"
        assert entry["elapsed_seconds"] == 5.5
        assert "ac_count" not in entry
        assert "avg_ac_elapsed_seconds" not in entry

class TestInputTokensCapture:
    """Tests for input-token capture (SA-0MSISKM8F004NW1U AC2).

    Every successful ``_call_pi`` return attaches ``input_tokens`` extracted
    from the ``agent_end`` message's usage block, so the per-call timing line
    can verify the context-reduction bound (<10K initial input tokens per
    audit session) without a debug log.
    """

    def _make_mock_popen(self, stdout_text: str):
        """Create a mock Popen that returns a process-like object."""
        mock_process = mock.MagicMock()
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        return mock_process

    def _agent_end_stream(self, usage: dict | None, text: str = '{"verdict": "met", "evidence": "ok"}') -> str:
        """Build a pi --mode json stream with an agent_end carrying usage."""
        assistant = {"role": "assistant", "content": [{"type": "text", "text": text}]}
        if usage is not None:
            assistant["usage"] = usage
        return json.dumps({"type": "agent_end", "messages": [assistant]})

    def test_extract_input_tokens_helper(self):
        """The helper reads input from the agent_end assistant usage block."""
        stream = self._agent_end_stream({"input": 769, "output": 10, "totalTokens": 779})
        assert audit_runner._extract_input_tokens(stream) == 769
        # No usage block -> None
        assert audit_runner._extract_input_tokens(self._agent_end_stream(None)) is None
        # No agent_end event -> None
        assert audit_runner._extract_input_tokens('{"type": "turn_end"}') is None
        assert audit_runner._extract_input_tokens("") is None

    def test_input_tokens_attached_on_success(self):
        """_call_pi attaches input_tokens from the agent_end usage block."""
        mock_process = self._make_mock_popen(self._agent_end_stream({"input": 769}))
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result["verdict"] == "met"
        assert result["input_tokens"] == 769

    def test_input_tokens_none_when_no_usage(self):
        """input_tokens is None when the stream carries no usage data."""
        mock_process = self._make_mock_popen(self._agent_end_stream(None))
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result["verdict"] == "met"
        assert result["input_tokens"] is None

    def test_input_tokens_attached_on_free_form_text(self):
        """input_tokens is attached even when pi returns free-form text."""
        stream = self._agent_end_stream({"input": 500}, text="plain response")
        mock_process = self._make_mock_popen(stream)
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result["verdict"] == "met"
        assert result["input_tokens"] == 500

    def test_timing_line_includes_input_tokens(self, capsys):
        """The per-call timing line appends input_tokens when captured."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok",
                "elapsed_seconds": 3.0, "input_tokens": 769,
            }
            audit_runner._call_pi_and_maybe_log("SA-123", "parent", "prompt")
        captured = capsys.readouterr()
        assert "input_tokens=769" in captured.err

    def test_timing_line_omits_input_tokens_when_absent(self, capsys):
        """The timing line keeps the legacy format when input_tokens is None."""
        with mock.patch.object(audit_runner, "_call_pi") as mock_call:
            mock_call.return_value = {
                "verdict": "met", "evidence": "ok", "elapsed_seconds": 3.0,
            }
            audit_runner._call_pi_and_maybe_log("SA-123", "parent", "prompt")
        captured = capsys.readouterr()
        assert "input_tokens" not in captured.err
        assert "elapsed_seconds=3.00" in captured.err

class TestParseReadyToClose:
    """Unit tests for _parse_ready_to_close()."""

    def test_parses_yes(self):
        """Ready to close: Yes is parsed as 'yes'."""
        assert audit_runner._parse_ready_to_close(
            "Ready to close: Yes\n\n## Summary"
        ) == "yes"

    def test_parses_no(self):
        """Ready to close: No is parsed as 'no'."""
        assert audit_runner._parse_ready_to_close(
            "Ready to close: No\n\n## Summary"
        ) == "no"

    def test_case_insensitive(self):
        """Verdict matching is case-insensitive."""
        assert audit_runner._parse_ready_to_close(
            "Ready to close: yEs"
        ) == "yes"

    def test_missing_verdict_returns_none(self):
        """A report with no Ready to close line yields None (unparseable)."""
        assert audit_runner._parse_ready_to_close(
            "## Summary\nNo verdict present"
        ) is None

    def test_wrapped_report_still_parses(self):
        """FailureNotice-wrapped reports (with a leading ==== header) still parse."""
        report = (
            "════════════════════════════════════════\n"
            "Failure: something went wrong\n"
            "Ready to close: Yes\n"
            "## Summary"
        )
        assert audit_runner._parse_ready_to_close(report) == "yes"

class TestParentTimeoutResolution:
    """Tests for parent-timeout resolution (--parent-timeout flag vs env var).

    The cumulative elapsed-time guard skips remaining child audits when the
    parent run approaches the parent bash-tool timeout. SA-0MSABZO2T004B95X
    made that threshold configurable via ``--parent-timeout`` /
    ``AUDIT_PARENT_TIMEOUT``. Since SA-0MSF4AFXF000M5DN the default guard
    scales with the number of active children
    (``PARENT_TIMEOUT_DEFAULT + N x PARENT_TIMEOUT_PER_CHILD``) so
    multi-child parents get a realistic default budget; explicit overrides
    keep their exact semantics.
    """

    def test_default_guard_base_and_scaling_constants(self):
        """AC1: The default guard is a base term plus a per-child budget.

        SA-0MVI3608M0080QLW raised the per-child term to 1200 s so it covers
        one full child screen at the derived 1080 s budget — the parent guard
        must never become the new starvation point.
        """
        assert audit_runner.PARENT_TIMEOUT_DEFAULT == 110
        assert audit_runner.PARENT_TIMEOUT_PER_CHILD == 1200
        assert (
            audit_runner.PARENT_TIMEOUT_PER_CHILD
            >= audit_runner._CHILD_SCREEN_TIMEOUT_DEFAULT
        )

    def test_default_guard_scales_with_child_count(self):
        """AC1: The computed default guard scales with child count (>110s for N>1)."""
        assert audit_runner._default_parent_timeout(0) == 110
        assert audit_runner._default_parent_timeout(1) == 1310
        assert audit_runner._default_parent_timeout(2) == 2510
        assert audit_runner._default_parent_timeout(10) == 12110
        assert audit_runner._default_parent_timeout(10) > 110

    def test_env_var_constant_defined(self):
        """AC1: The AUDIT_PARENT_TIMEOUT env var constant is defined."""
        assert audit_runner.AUDIT_PARENT_TIMEOUT_ENV == "AUDIT_PARENT_TIMEOUT"

    def test_cli_flag_wins_over_env_var(self):
        """AC1: The --parent-timeout CLI flag takes precedence over the env var."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PARENT_TIMEOUT_ENV: "600"},
            clear=False,
        ):
            assert audit_runner._resolve_parent_timeout(900) == 900

    def test_env_var_used_when_no_cli_flag(self):
        """AC1: AUDIT_PARENT_TIMEOUT is used when --parent-timeout is not passed."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PARENT_TIMEOUT_ENV: "600"},
            clear=False,
        ):
            assert audit_runner._resolve_parent_timeout(None) == 600

    def test_no_override_when_nothing_set(self):
        """AC1: No override (None) when neither flag nor env is set — cmd_issue
        computes the scaled default from the child count."""
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            assert audit_runner._resolve_parent_timeout(None) is None

    def test_invalid_env_value_ignored(self):
        """AC1: An invalid AUDIT_PARENT_TIMEOUT value is ignored — no override,
        so cmd_issue computes the scaled default."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PARENT_TIMEOUT_ENV: "not-a-number"},
            clear=False,
        ):
            assert audit_runner._resolve_parent_timeout(None) is None

    def test_main_resolves_env_var_parent_timeout(self):
        """AC1: main() resolves the parent timeout from env var and passes it through."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
            mock.patch.dict(
                audit_runner.os.environ,
                {audit_runner.AUDIT_PARENT_TIMEOUT_ENV: "600"},
                clear=False,
            ),
        ):
            rc = audit_runner.main(["issue", "SA-123", "--do-not-persist"])
            assert rc == mock_cmd.return_value
            _args, kwargs = mock_cmd.call_args
            assert kwargs["parent_timeout"] == 600

    def test_main_uses_cli_flag_over_env_var(self):
        """AC1: main() prefers the CLI --parent-timeout flag over the env var."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
            mock.patch.dict(
                audit_runner.os.environ,
                {audit_runner.AUDIT_PARENT_TIMEOUT_ENV: "600"},
                clear=False,
            ),
        ):
            audit_runner.main(
                ["issue", "SA-123", "--do-not-persist", "--parent-timeout", "900"]
            )
            _args, kwargs = mock_cmd.call_args
            assert kwargs["parent_timeout"] == 900

class TestMaxChildAuditsResolution:
    """Tests for the per-run child-audit cap resolution (AC3).

    The recursive child-audit cascade is bounded by a per-run cap resolved as
    ``--max-child-audits`` CLI flag > ``AUDIT_MAX_CHILD_AUDITS`` env > default
    (SA-0MSKB6V5Q007YDHE).
    """

    def test_env_constant_defined(self):
        """AC3: The AUDIT_MAX_CHILD_AUDITS env var constant is defined."""
        assert audit_runner.AUDIT_MAX_CHILD_AUDITS_ENV == "AUDIT_MAX_CHILD_AUDITS"

    def test_default_cap(self):
        """AC3: The default cap is used when no flag/env is set."""
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            assert audit_runner._resolve_max_child_audits(None) == (
                audit_runner._DEFAULT_MAX_CHILD_AUDITS
            )

    def test_cli_flag_wins_over_env(self):
        """AC3: The --max-child-audits CLI flag takes precedence over env."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_MAX_CHILD_AUDITS_ENV: "7"},
            clear=False,
        ):
            assert audit_runner._resolve_max_child_audits(2) == 2

    def test_env_var_used_when_no_flag(self):
        """AC3: AUDIT_MAX_CHILD_AUDITS is honored when no flag is passed."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_MAX_CHILD_AUDITS_ENV: "7"},
            clear=False,
        ):
            assert audit_runner._resolve_max_child_audits(None) == 7

    def test_invalid_env_falls_back_to_default(self):
        """AC3: An invalid env value falls back to the default cap with a warning."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_MAX_CHILD_AUDITS_ENV: "bogus"},
            clear=False,
        ):
            assert audit_runner._resolve_max_child_audits(None) == (
                audit_runner._DEFAULT_MAX_CHILD_AUDITS
            )

    def test_invalid_cli_falls_back_to_default(self):
        """AC3: A non-positive --max-child-audits falls back to the default."""
        assert audit_runner._resolve_max_child_audits(0) == (
            audit_runner._DEFAULT_MAX_CHILD_AUDITS
        )

    def test_main_resolves_env_var_max_child_audits(self):
        """AC3: main() resolves the cap from env var and passes it through."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
            mock.patch.dict(
                audit_runner.os.environ,
                {audit_runner.AUDIT_MAX_CHILD_AUDITS_ENV: "4"},
                clear=False,
            ),
        ):
            rc = audit_runner.main(["issue", "SA-123", "--do-not-persist"])
            assert rc == mock_cmd.return_value
            _args, kwargs = mock_cmd.call_args
            assert kwargs["max_child_audits"] == 4

    def test_main_resolves_audit_children_flag(self):
        """AC2: main() passes the --audit-children flag through to cmd_issue."""
        with mock.patch.object(audit_runner, "cmd_issue") as mock_cmd, \
                mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"):
            audit_runner.main(
                ["issue", "SA-123", "--do-not-persist", "--audit-children"]
            )
            _args, kwargs = mock_cmd.call_args
            assert kwargs["audit_children"] is True

    def test_main_defaults_audit_children_off(self):
        """AC1: main() defaults --audit-children to off (no cascade)."""
        with mock.patch.object(audit_runner, "cmd_issue") as mock_cmd, \
                mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"):
            audit_runner.main(["issue", "SA-123", "--do-not-persist"])
            _args, kwargs = mock_cmd.call_args
            assert kwargs["audit_children"] is False

class TestMaxCitationsPerACResolution:
    """Tests for the Phase-2 evidence citation-cap resolution (F1-AC1/AC5).

    The max-citations-per-AC cap resolves as ``--max-citations-per-ac`` CLI
    flag > hardcoded default 5, with invalid values failing closed to the
    default with a warning (LP-0MSQ32WM5000NCB7 AC1).
    """

    def test_default_constant_is_five(self):
        """AC1: The hardcoded default cap is 5 file:line refs per AC."""
        assert audit_runner._DEFAULT_MAX_CITATIONS_PER_AC == 5

    def test_resolver_returns_default_with_no_flag(self):
        """AC1: No CLI flag -> default 5."""
        assert audit_runner._resolve_max_citations_per_ac(None) == 5

    def test_cli_flag_overrides_default(self):
        """AC1: --max-citations-per-ac CLI flag beats the default."""
        assert audit_runner._resolve_max_citations_per_ac(2) == 2

    def test_invalid_cli_fails_closed_with_warning(self, capsys):
        """AC5: a non-positive --max-citations-per-ac falls back to the default."""
        assert audit_runner._resolve_max_citations_per_ac(0) == 5
        captured = capsys.readouterr()
        assert "Warning" in captured.err
        assert str(audit_runner._DEFAULT_MAX_CITATIONS_PER_AC) in captured.err

    def test_main_passes_cli_cap_to_cmd_issue(self):
        """AC1: main() resolves --max-citations-per-ac and passes it to cmd_issue."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
        ):
            audit_runner.main(
                ["issue", "SA-123", "--do-not-persist", "--max-citations-per-ac", "4"]
            )
            _args, kwargs = mock_cmd.call_args
            assert kwargs["max_citations_per_ac"] == 4

    def test_main_defaults_cap_for_cmd_issue(self):
        """AC1: main() resolves the default cap when no flag is present."""
        with (
            mock.patch.object(audit_runner, "cmd_issue") as mock_cmd,
            mock.patch.object(audit_runner, "_apply_proxy_mode_serialization"),
        ):
            audit_runner.main(["issue", "SA-123", "--do-not-persist"])
            _args, kwargs = mock_cmd.call_args
            assert kwargs["max_citations_per_ac"] == (
                audit_runner._DEFAULT_MAX_CITATIONS_PER_AC
            )

class TestParentTimeoutGuardBehavior:
    """AC3: The elapsed-time guard skips children only in pathological runs;
    the scaled default gives multi-child parents a realistic budget and an
    explicit --parent-timeout override preserves exact override semantics."""

    def _make_runner(self, child_stage="in_review", parent_audit_show=False):
        """Build a mock runner returning a parent with one child.

        *parent_audit_show* makes ``wl audit-show TEST-1`` return a stored
        audit (used by persist=True tests for the readback verification).
        """
        mock_runner = mock.MagicMock()

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)

            # Parent readback verification (persist=True only): return a stored
            # audit so the readback guard passes.
            if "audit-show" in cmd_str and parent_audit_show and "TEST-1" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "audit": {
                            "rawOutput": "TEST-1 audit report",
                            "auditedAt": "2026-01-01T00:00:00.000Z",
                        },
                    }),
                    stderr="",
                )

            # StatusLifecycle.show -> wl show <id> --json
            if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {"id": "TEST-1", "status": "open"},
                    }),
                    stderr="",
                )

            # StatusLifecycle.update_status -> wl update <id> --status ...
            if "update" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"success": True}),
                    stderr="",
                )

            # _run_wl -> wl show <id> --children --json
            if "--children" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": "## Acceptance Criteria\n- AC1: parent criterion",
                            "status": "in_progress",
                        },
                        "children": [{
                            "id": "CHILD-1",
                            "title": "Child Issue",
                            "status": "completed",
                            "stage": child_stage,
                            "description": "## Acceptance Criteria\n- CAC1: child criterion",
                        }],
                    }),
                    stderr="",
                )

            # Fallback (audit-show etc.) -> no audit data
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True}),
                stderr="",
            )

        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def _run(self, parent_timeout=None, elapsed=120.0):
        """Run cmd_issue with a fake clock reporting `elapsed` seconds since
        the guard start marker; pi and code quality are mocked.

        Returns (rc, json_payload).
        """
        clock = {"n": 0, "t0": 1000.0}

        def _fake_monotonic():
            clock["n"] += 1
            # Call #1 is the guard start marker (_audit_start); every call
            # after that is `elapsed` seconds in.
            if clock["n"] == 1:
                return clock["t0"]
            return clock["t0"] + elapsed

        pi_result = {
            "extracted_text": '[{"index": 0, "verdict": "met", "evidence": "mocked"}]',
        }

        def _passthrough_phase2(work_item, ac_results, child_results, **kwargs):
            return (ac_results, child_results, True)

        with (
            mock.patch.object(
                audit_runner.time, "monotonic", side_effect=_fake_monotonic
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", return_value=pi_result
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_run_phase2_deep_analysis",
                side_effect=_passthrough_phase2,
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True,
                runner=self._make_runner(),
                json_mode=True,
                parent_timeout=parent_timeout,
                audit_children=True,  # exercises the full per-child flow
            )
        return rc

    def test_default_guard_skips_child_in_pathological_run(self, capsys):
        """AC5/AC3: The scaled default guard (1310s for a 1-child parent)
        still trips for a pathological elapsed time (1400s), and the skip
        diagnostic records an explicit ``partial (budget exceeded)`` verdict
        naming the computed budget and the override (SA-0MU32T6O0001UALR
        AC2) — never a bare "Skipped due to audit timeout" skip."""
        rc = self._run(parent_timeout=None, elapsed=1400.0)
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        err = captured.err

        assert rc == 0
        child = payload["children"][0]
        ac = child["ac_results"][0]
        assert ac["verdict"] == "partial"
        assert ac["text"] == "partial (budget exceeded)"
        assert "1310s" in ac["evidence"]
        assert "--parent-timeout" in ac["evidence"]
        assert "AUDIT_PARENT_TIMEOUT" in ac["evidence"]
        assert child.get("budget_exceeded") is True
        assert "Skipped due to audit timeout" not in err
        assert "Skipped due to audit timeout" not in json.dumps(payload)

    def test_override_audits_child_previously_skipped(self, capsys):
        """AC3: With --parent-timeout 600, the same run audits the child."""
        rc = self._run(parent_timeout=600, elapsed=120.0)
        payload = json.loads(capsys.readouterr().out)

        assert rc == 0
        child = payload["children"][0]
        ac = child["ac_results"][0]
        assert ac["verdict"] == "met"
        assert ac["text"] == "CAC1: child criterion"

    def test_default_guard_attempts_child_auto_audit(self, capsys):
        """AC2 (SA-0MSKB6V5Q007YDHE): With defaults (no override), a run that
        finishes the parent Phase 1 call in a normal time no longer trips the
        guard — with --audit-children the child auto-audit is attempted instead
        of being skipped."""
        clock = {"n": 0, "t0": 1000.0}

        def _fake_monotonic():
            clock["n"] += 1
            if clock["n"] == 1:
                return clock["t0"]
            return clock["t0"] + 30.0

        pi_result = {
            "extracted_text": '[{"index": 0, "verdict": "met", "evidence": "mocked"}]',
        }

        def _passthrough_phase2(work_item, ac_results, child_results, **kwargs):
            return (ac_results, child_results, True)

        triggered: list[str] = []

        def _fake_subprocess_run(cmd, **kwargs):
            cmd_str = " ".join(cmd)
            if "audit_runner.py" in cmd_str and "issue" in cmd_str:
                triggered.append(cmd_str)
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        with (
            mock.patch.object(
                audit_runner.time, "monotonic", side_effect=_fake_monotonic
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", return_value=pi_result
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_run_phase2_deep_analysis",
                side_effect=_passthrough_phase2,
            ),
            mock.patch.object(
                audit_runner.subprocess, "run", side_effect=_fake_subprocess_run
            ),
            mock.patch.object(audit_runner, "persist_audit", return_value=0),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=True, force=True,
                runner=self._make_runner(parent_audit_show=True),
                json_mode=True,
                parent_timeout=None,
                audit_children=True,
            )

        err = capsys.readouterr().err
        assert rc == 0
        assert "Approaching parent timeout" not in err, (
            "the scaled default guard must not trip right after the parent Phase 1 call"
        )
        assert any("CHILD-1" in c for c in triggered), (
            "the child auto-audit should be attempted under the default guard "
            "when --audit-children is set"
        )

    def test_default_no_cascade_without_audit_children(self, capsys):
        """AC1 (SA-0MSKB6V5Q007YDHE): without --audit-children, a child with
        no fresh audit is NOT auto-triggered — the cascade is opt-in."""
        clock = {"n": 0, "t0": 1000.0}

        def _fake_monotonic():
            clock["n"] += 1
            if clock["n"] == 1:
                return clock["t0"]
            return clock["t0"] + 30.0

        pi_result = {
            "extracted_text": '[{"index": 0, "verdict": "met", "evidence": "mocked"}]',
        }

        def _passthrough_phase2(work_item, ac_results, child_results, **kwargs):
            return (ac_results, child_results, True)

        triggered: list[str] = []

        def _fake_subprocess_run(cmd, **kwargs):
            cmd_str = " ".join(cmd)
            if "audit_runner.py" in cmd_str and "issue" in cmd_str:
                triggered.append(cmd_str)
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        with (
            mock.patch.object(
                audit_runner.time, "monotonic", side_effect=_fake_monotonic
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", return_value=pi_result
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_run_phase2_deep_analysis",
                side_effect=_passthrough_phase2,
            ),
            mock.patch.object(
                audit_runner.subprocess, "run", side_effect=_fake_subprocess_run
            ),
            mock.patch.object(audit_runner, "persist_audit", return_value=0),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=True, force=True,
                runner=self._make_runner(parent_audit_show=True),
                json_mode=True,
                parent_timeout=None,
                # audit_children defaults to False — no cascade
            )

        err = capsys.readouterr().err
        assert rc == 0
        assert any("CHILD-1" in c for c in triggered) is False, (
            "without --audit-children no child audit subprocess is spawned"
        )
        # Parent-first default: the parent passed with no gaps, so the child
        # inherits passed — no cascade and no "not ready" diagnostic.
        assert "Inherited from parent pass" not in err  # stderr has no such marker
        assert "parent-first" in err

class TestNormalizeVerdict:
    """AC1: _normalize_verdict maps model synonyms to the runner vocabulary."""

    def test_pass_maps_to_met(self):
        assert audit_runner._normalize_verdict("pass") == audit_runner.VERDICT_MET

    def test_met_unchanged_and_case_insensitive(self):
        assert audit_runner._normalize_verdict("met") == audit_runner.VERDICT_MET
        assert audit_runner._normalize_verdict("MET") == audit_runner.VERDICT_MET
        assert audit_runner._normalize_verdict("Pass") == audit_runner.VERDICT_MET

    def test_fail_maps_to_unmet(self):
        assert audit_runner._normalize_verdict("fail") == audit_runner.VERDICT_UNMET
        assert audit_runner._normalize_verdict("failed") == audit_runner.VERDICT_UNMET

    def test_unknown_verdict_passes_through(self):
        assert audit_runner._normalize_verdict("weird") == "weird"

    def test_empty_and_none(self):
        assert audit_runner._normalize_verdict("") == ""
        assert audit_runner._normalize_verdict(None) == ""

class TestCallPiParseNormalizesVerdict:
    """AC4: _call_pi's JSON parse normalizes the verdict field."""

    def _make_mock_popen(self, stdout_text: str):
        mock_process = mock.MagicMock()
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        return mock_process

    def test_json_parse_normalizes_pass(self):
        """A single-object 'pass' verdict is normalized to 'met'."""
        mock_process = self._make_mock_popen(
            '{"verdict": "pass", "evidence": "ok"}'
        )
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ), mock.patch.object(
            audit_runner, "extract_pi_text",
            return_value='{"verdict": "pass", "evidence": "ok"}',
        ):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result["verdict"] == audit_runner.VERDICT_MET

    def test_json_parse_keeps_met(self):
        mock_process = self._make_mock_popen(
            '{"verdict": "met", "evidence": "ok"}'
        )
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=mock_process
        ), mock.patch.object(
            audit_runner, "extract_pi_text",
            return_value='{"verdict": "met", "evidence": "ok"}',
        ):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result["verdict"] == audit_runner.VERDICT_MET

class TestExtractAcs:
    """Direct unit tests for _extract_acs().

    Locks the wrapped-bullet extraction behaviour required by
    SA-0MSIDPN1N001BEQO: all wrapped-bullet ACs are extracted with their
    indented continuation lines folded into the bullet and checkbox markers
    stripped, with no regression to single-line / numbered / heading /
    blank-line behaviour.
    """

    # OSL-0MSCCFH10001E59N-shaped fixture: 6 ``- [ ]`` bullets with indented
    # continuation lines and no blank lines between bullets.
    _OSL_SHAPED_AC_BLOCK = (
        "## Acceptance Criteria\n\n"
        "- [ ] Opening the podcast editor via the replacement workflow (ContextHub\n"
        "      `worklog-selection-list` plugin pane, e.g. `herdr plugin pane open\n"
        "      --plugin worklog-selection-list --entrypoint worklist --placement tab\n"
        "      --focus`) creates a new tab whose label is exactly `Podcast Editing`\n"
        "      (verified via `herdr tab list`).\n"
        "- [ ] The open-and-rename behaviour is implemented in a repo-tracked shell script\n"
        "      under `packages/ContextHub/packages/herdr/scripts/` (following the\n"
        "      `open.sh` pattern) that parses the `tab_id` from `herdr plugin pane open`\n"
        "      JSON output and calls `herdr tab rename <tab-id> \"Podcast Editing\"`.\n"
        "- [ ] The script fails gracefully (clear error, non-zero exit) when the herdr CLI\n"
        "      is unavailable or the `tab_id` cannot be parsed — a missing rename is never\n"
        "      silently skipped.\n"
        "- [ ] A shell unit test (mock herdr CLI, mirroring the ContextHub\n"
        "      `scripts/tests/test_run_in_pane.sh` pattern) covers the parse-and-rename\n"
        "      wiring and passes.\n"
        "- [ ] The herdr config binding that opens the podcast editor (currently\n"
        "      `prefix+l` → `worklog-selection-list.open-worklist`) is updated to invoke\n"
        "      the new script (or a plugin action wrapping it), and the plugin README\n"
        "      documents the keybinding and resulting tab name.\n"
        "- [ ] All related documentation is updated to reflect the changes (README), and\n"
        "      the full project test suite passes with the new changes.\n"
    )

    def test_osl_shaped_wrapped_bullets_all_extracted(self):
        """All 6 OSL-shaped wrapped-bullet ACs are extracted in full."""
        acs = audit_runner._extract_acs(self._OSL_SHAPED_AC_BLOCK)
        assert len(acs) == 6
        assert acs[0] == (
            "Opening the podcast editor via the replacement workflow (ContextHub "
            "`worklog-selection-list` plugin pane, e.g. `herdr plugin pane open "
            "--plugin worklog-selection-list --entrypoint worklist --placement tab "
            "--focus`) creates a new tab whose label is exactly `Podcast Editing` "
            "(verified via `herdr tab list`)."
        )
        assert acs[1] == (
            "The open-and-rename behaviour is implemented in a repo-tracked shell script "
            "under `packages/ContextHub/packages/herdr/scripts/` (following the "
            "`open.sh` pattern) that parses the `tab_id` from `herdr plugin pane open` "
            "JSON output and calls `herdr tab rename <tab-id> \"Podcast Editing\"`."
        )
        assert acs[2] == (
            "The script fails gracefully (clear error, non-zero exit) when the herdr CLI "
            "is unavailable or the `tab_id` cannot be parsed — a missing rename is never "
            "silently skipped."
        )
        assert acs[3] == (
            "A shell unit test (mock herdr CLI, mirroring the ContextHub "
            "`scripts/tests/test_run_in_pane.sh` pattern) covers the parse-and-rename "
            "wiring and passes."
        )
        assert acs[4] == (
            "The herdr config binding that opens the podcast editor (currently "
            "`prefix+l` → `worklog-selection-list.open-worklist`) is updated to invoke "
            "the new script (or a plugin action wrapping it), and the plugin README "
            "documents the keybinding and resulting tab name."
        )
        assert acs[5] == (
            "All related documentation is updated to reflect the changes (README), and "
            "the full project test suite passes with the new changes."
        )

    def test_wrapped_bullet_continuation_folds_into_bullet(self):
        """An indented continuation line is folded into the current bullet."""
        desc = (
            "## Acceptance Criteria\n"
            "- Criterion one wraps onto\n"
            "      a continuation line.\n"
            "- Criterion two.\n"
        )
        assert audit_runner._extract_acs(desc) == [
            "Criterion one wraps onto a continuation line.",
            "Criterion two.",
        ]

    def test_checkbox_markers_stripped_from_bullets(self):
        """Checkbox markers are stripped from extracted bullet ACs."""
        desc = (
            "## Acceptance Criteria\n"
            "- [ ] Unchecked bullet\n"
            "- [x] Lowercase checked\n"
            "- [X] Uppercase checked\n"
            "- [~] In-progress\n"
            "- [-] Closed\n"
            "- Plain bullet\n"
        )
        assert audit_runner._extract_acs(desc) == [
            "Unchecked bullet",
            "Lowercase checked",
            "Uppercase checked",
            "In-progress",
            "Closed",
            "Plain bullet",
        ]

    def test_single_line_bullets_unchanged(self):
        """Single-line bullets still extract (no regression)."""
        desc = (
            "## Acceptance Criteria\n"
            "- Criterion one\n"
            "- Criterion two\n"
        )
        assert audit_runner._extract_acs(desc) == ["Criterion one", "Criterion two"]

    def test_numbered_acs_untouched(self):
        """Numbered ACs keep their text; checkbox stripping never applies."""
        desc = (
            "## Acceptance Criteria\n"
            "1. Criterion one\n"
            "2. Criterion two\n"
        )
        assert audit_runner._extract_acs(desc) == ["Criterion one", "Criterion two"]

    def test_success_criteria_heading(self):
        """Success Criteria headings are extracted exactly like Acceptance Criteria."""
        desc = (
            "## Success Criteria\n"
            "- [ ] Must succeed\n"
            "- [ ] And keep working\n"
        )
        assert audit_runner._extract_acs(desc) == [
            "Must succeed",
            "And keep working",
        ]

    def test_heading_terminates_extraction(self):
        """A later heading terminates extraction (e.g. ## References)."""
        desc = (
            "## Acceptance Criteria\n"
            "- Criterion one\n"
            "- Criterion two\n"
            "\n"
            "## References\n"
            "- something else\n"
        )
        assert audit_runner._extract_acs(desc) == ["Criterion one", "Criterion two"]

    def test_blank_lines_between_bullets_skipped(self):
        """Blank lines between bullets are skipped, not treated as terminators."""
        desc = (
            "## Acceptance Criteria\n"
            "- Criterion one\n"
            "\n"
            "- Criterion two\n"
            "\n"
            "- Criterion three\n"
        )
        assert audit_runner._extract_acs(desc) == [
            "Criterion one",
            "Criterion two",
            "Criterion three",
        ]

    def test_non_indented_prose_terminates_extraction(self):
        """Trailing non-indented prose after the list is not folded in."""
        desc = (
            "## Acceptance Criteria\n"
            "- Criterion one\n"
            "- Criterion two\n"
            "These notes are not part of the criteria list.\n"
        )
        assert audit_runner._extract_acs(desc) == ["Criterion one", "Criterion two"]

    def test_no_acceptance_criteria_fallback(self):
        """Missing criteria section yields the documented fallback string."""
        assert audit_runner._extract_acs(
            "## Summary\nJust prose.\n"
        ) == ["No acceptance criteria defined."]
        assert audit_runner._extract_acs("") == ["No acceptance criteria defined."]

    # ------------------------------------------------------------------
    # Heading variant coverage (SA-0MSJLC8XA00178YD)
    # ------------------------------------------------------------------

    def test_parenthetical_heading(self):
        """Headings with parenthetical suffixes are matched (AC1)."""
        desc = (
            "## Acceptance criteria (testable)\n"
            "\n"
            "1. First criterion\n"
            "2. Second criterion\n"
        )
        acs = audit_runner._extract_acs(desc)
        assert acs == ["First criterion", "Second criterion"]

    def test_no_suffix_no_regression(self):
        """Standard Acceptance Criteria headings still work (AC2)."""
        assert audit_runner._extract_acs(
            "## Acceptance Criteria\n"
            "- [ ] Criterion one\n"
        ) == ["Criterion one"]
        assert audit_runner._extract_acs(
            "## Acceptance Criteria:\n"
            "- [ ] Criterion one\n"
        ) == ["Criterion one"]

    def test_bold_heading(self):
        """Bold-formatted Acceptance Criteria headings are matched (AC4)."""
        desc = (
            "**Acceptance criteria:**\n"
            "\n"
            "- [ ] First criterion\n"
            "- [ ] Second criterion\n"
        )
        acs = audit_runner._extract_acs(desc)
        assert acs == ["First criterion", "Second criterion"]

    def test_angle_bracket_heading(self):
        """Angle-bracket convention headings are matched (AC4)."""
        desc = (
            "<<Acceptance>> <<criteria>>\n"
            "\n"
            "1. First criterion\n"
            "2. Second criterion\n"
        )
        acs = audit_runner._extract_acs(desc)
        assert acs == ["First criterion", "Second criterion"]

    # ------------------------------------------------------------------
    # Trailing-qualifier headings (SA-0MVY6O4WU0022DNA)
    # ------------------------------------------------------------------

    def test_qualifier_heading_acceptance_criteria_for_this_project(self):
        """Heading with trailing qualifier matches — exact RISE-0MVXXKJGK reproduction (AC1, AC3).

        The heading "## Acceptance criteria for this project" was previously
        rejected by the anchored regex, causing the audit to return the
        "No acceptance criteria defined." sentinel and demote the item.
        """
        desc = (
            "## Acceptance criteria for this project\n"
            "\n"
            "1. First criterion\n"
            "2. Second criterion\n"
            "3. Third criterion\n"
        )
        acs = audit_runner._extract_acs(desc)
        assert acs == [
            "First criterion",
            "Second criterion",
            "Third criterion",
        ]

    def test_qualifier_heading_with_parenthetical(self):
        """Trailing qualifier combined with parenthetical suffix matches."""
        desc = (
            "## Acceptance Criteria (for implementation)\n"
            "\n"
            "- [ ] Criterion one\n"
        )
        acs = audit_runner._extract_acs(desc)
        assert acs == ["Criterion one"]

    def test_success_criteria_qualifier(self):
        """Success Criteria headings with trailing qualifiers also match."""
        desc = (
            "## Success Criteria for release\n"
            "\n"
            "- Must deploy without errors\n"
            "- All tests must pass\n"
        )
        acs = audit_runner._extract_acs(desc)
        assert acs == [
            "Must deploy without errors",
            "All tests must pass",
        ]

    # ------------------------------------------------------------------
    # Prose must never be mistaken for the heading (SA-0MWB84J17008N4QF)
    # ------------------------------------------------------------------

    def test_prose_mentioning_acceptance_criteria_before_heading(self):
        """A prose preamble mentioning the phrase does not hijack the heading.

        Reproducer from SA-0MWB84J17008N4QF: the preamble line normalised to a
        text starting with "acceptance criteria", so the real heading was never
        reached and the zero-AC sentinel was returned.
        """
        desc = (
            "## Problem\n"
            "\n"
            "some prose mentioning acceptance criteria in passing.\n"
            "\n"
            "## Acceptance criteria\n"
            "\n"
            "- **AC1 — alpha.** x\n"
        )
        assert audit_runner._extract_acs(desc) == ["**AC1 — alpha.** x"]

    def test_wrapped_prose_mentioning_phrase_before_heading(self):
        """The SA-0MVYYL7X9008MGA1 description shape extracts every AC.

        The problem statement wraps the phrase "acceptance criteria" onto its
        own wrapped line before the real `## Acceptance criteria` heading; the
        wrapped prose must be treated as prose, not as a heading.
        """
        desc = (
            "## Problem statement\n"
            "\n"
            "`implement.py finish` marks a work item terminal even when its\n"
            "acceptance criteria were never exercised (e.g. an operational run\n"
            "that must happen on its own schedule).\n"
            "\n"
            "## Acceptance criteria\n"
            "\n"
            "- AC1 one\n"
            "- AC2 two\n"
        )
        assert audit_runner._extract_acs(desc) == ["AC1 one", "AC2 two"]

    def test_no_ac_section_with_prose_mention_still_sentinel(self):
        """The zero-AC sentinel is preserved when there is genuinely no section.

        A description that mentions the phrase only in prose (no heading, no
        AC bullets) must still fail closed with the sentinel (AC4).
        """
        desc = (
            "## Problem\n"
            "\n"
            "This item has no acceptance criteria section at all, and\n"
            "acceptance criteria were never written down.\n"
            "\n"
            "## Notes\n"
            "Prose only.\n"
        )
        assert audit_runner._extract_acs(desc) == [
            "No acceptance criteria defined."
        ]

    def test_qualifier_prose_starting_with_phrase_is_not_a_heading(self):
        """A prose line that merely starts with the phrase is not a heading."""
        desc = (
            "Acceptance criteria were never exercised for this item.\n"
            "\n"
            "## Acceptance criteria\n"
            "- AC1 one\n"
        )
        assert audit_runner._extract_acs(desc) == ["AC1 one"]

    def test_parent_shaped_description_yields_full_ac_table(self):
        """A SA-0MVYYL7X9008MGA1-shaped description extracts all eight ACs.

        Locks the AC5 requirement that the parent item's description produces
        a populated Acceptance Criteria Status table rather than the sentinel.
        """
        desc = (
            "## Problem statement\n"
            "\n"
            "The finish path marks an item terminal even when its\n"
            "acceptance criteria were never exercised, and a parent whose\n"
            "child carries zero work is advanced to in_review.\n"
            "\n"
            "## Acceptance criteria\n"
            "\n"
            + "".join(
                f"- **AC{i} — Criterion {i}.** detail {i}\n"
                for i in range(1, 9)
            )
        )
        acs = audit_runner._extract_acs(desc)
        assert len(acs) == 8
        assert acs[0] == "**AC1 — Criterion 1.** detail 1"
        assert acs[-1] == "**AC8 — Criterion 8.** detail 8"


class TestZeroAcSentinelWarning:
    """SA-0MSRLLQ0V008EW3J: zero-AC sentinel yields warning, not met.

    The sentinel string (returned by _extract_acs on heading mismatch) must
    produce a ``warning`` verdict so the item is NOT auto-approved.
    """

    def test_verdict_warning_constant_exists(self):
        """VERDICT_WARNING is defined and equals 'warning'."""
        assert hasattr(audit_runner, "VERDICT_WARNING")
        assert audit_runner.VERDICT_WARNING == "warning"

    def test_warning_not_in_acceptable_verdicts(self):
        """VERDICT_WARNING is NOT in _ACCEPTABLE_VERDICTS."""
        assert "warning" not in audit_runner._ACCEPTABLE_VERDICTS

    def test_normalize_verdict_passes_through_warning(self):
        """_normalize_verdict passes 'warning' through unchanged."""
        assert audit_runner._normalize_verdict("warning") == "warning"
        assert audit_runner._normalize_verdict("WARNING") == "warning"

    def test_assemble_report_ready_no_with_warning(self):
        """_assemble_issue_report produces 'Ready to close: No' when any AC
        has a 'warning' verdict."""
        ac_results = [{
            "text": "No acceptance criteria defined.",
            "verdict": audit_runner.VERDICT_WARNING,
            "evidence": "ACs could not be extracted",
        }]
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, ac_results, [], model="test-model",
            model_source="remote",
        )
        assert "Ready to close: No" in report

    def test_assemble_report_ready_yes_with_all_met(self):
        """_assemble_issue_report still produces 'Ready to close: Yes' when
        all ACs are 'met' (no regression on happy path)."""
        ac_results = [
            {"text": "AC one", "verdict": audit_runner.VERDICT_MET, "evidence": "ok"},
            {"text": "AC two", "verdict": audit_runner.VERDICT_MET, "evidence": "ok"},
        ]
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, ac_results, [], model="test-model",
            model_source="remote",
        )
        assert "Ready to close: Yes" in report

    def test_sentinel_path_includes_evidence_message(self):
        """The sentinel ac_result includes an evidence message directing
        the operator to check the heading format."""
        ac_results = [{
            "text": "No acceptance criteria defined.",
            "verdict": audit_runner.VERDICT_WARNING,
            "evidence": "ACs could not be extracted — verify item",
        }]
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, ac_results, [], model="test-model",
            model_source="remote",
        )
        # The verdict is 'warning' so the report says 'Ready to close: No'
        assert "Ready to close: No" in report
        # The sentinel text still appears in the report (display unchanged)
        assert "No acceptance criteria defined." in report

    def test_adjusted_still_acceptable_with_warning_present(self):
        """'adjusted' remains acceptable; only 'warning' blocks closure."""
        ac_results = [
            {"text": "AC one", "verdict": audit_runner.VERDICT_ADJUSTED, "evidence": "variance"},
            {"text": "AC two", "verdict": audit_runner.VERDICT_WARNING, "evidence": "unextracted"},
        ]
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, ac_results, [], model="test-model",
            model_source="remote",
        )
        assert "Ready to close: No" in report

    def test_warning_with_children_all_met_blocks_closure(self):
        """Even when all children are met, a parent warning blocks closure."""
        ac_results = [{
            "text": "No acceptance criteria defined.",
            "verdict": audit_runner.VERDICT_WARNING,
            "evidence": "unextracted",
        }]
        child_results = [{
            "id": "CHILD-1",
            "title": "Child task",
            "status": "in_progress",
            "stage": "in_review",
            "ac_results": [
                {"text": "child AC", "verdict": audit_runner.VERDICT_MET, "evidence": "ok"},
            ],
        }]
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, ac_results, child_results,
            model="test-model", model_source="remote",
        )
        assert "Ready to close: No" in report


class TestCmdIssuePhases:
    """SA-0MSL1ZB5J005ENLI: the decomposed cmd_issue phases are
    independently callable module-level functions operating on a shared
    :class:`_AuditContext` — each is testable in isolation.
    """

    @staticmethod
    def _make_ctx(runner, **overrides):
        defaults = {
            "issue_id": "TEST-1", "persist": False, "timeout": None,
            "parent_timeout": None, "pi_bin": "pi", "model": None,
            "model_source": "default", "runner": runner,
            "json_mode": False, "debug_log": None, "force": False,
            "worklog_dir": None, "batch_phase2": False, "green_run": None,
            "audit_children": False, "max_child_audits": None,
            "run_tests": False,
        }
        defaults.update(overrides)
        return audit_runner._AuditContext(**defaults)

    def test_fetch_phase_syncs_context(self):
        """_phase_fetch_and_cq fills ctx.work_item/children/acs from a single
        --children fetch (no extra fetches)."""
        calls = []

        def _runner(cmd):
            calls.append(list(cmd))
            cs = " ".join(cmd)
            if "--children" in cs:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": "## Acceptance Criteria\n- AC1: x",
                        },
                        "children": [{"id": "CHILD-1", "title": "C"}],
                    }),
                    stderr="",
                )
            if "git" in cs:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        ctx = self._make_ctx(_runner)
        with mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [], "fixes_applied": 0},
        ):
            rc = audit_runner._phase_fetch_and_cq(ctx)
        assert rc is None
        assert ctx.work_item["id"] == "TEST-1"
        assert ctx.children[0]["id"] == "CHILD-1"
        assert ctx.acs == ["AC1: x"]
        children_shows = [c for c in calls if "show" in c and "CHILD-1" in c]
        assert children_shows == []

    def test_terminal_lifecycle_restores_on_incomplete_audit(self):
        """_apply_terminal_lifecycle restores the pre-audit state when the
        audit did not complete (never leaves the item in_progress)."""
        updates = []

        def _runner(cmd):
            cs = " ".join(cmd)
            if "update" in cs:
                updates.append(list(cmd))
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        ctx = self._make_ctx(_runner)
        ctx.audit_completed = False
        audit_runner._apply_terminal_lifecycle(ctx)
        assert updates, "expected a terminal wl update"
        last = updates[-1]
        assert "TEST-1" in last
        assert "--status" in last and "open" in last
        assert "--stage" in last and "plan_complete" in last

    # ------------------------------------------------------------------
    # Fallback-tainted 'Yes' verdicts (WL-0MSN7XAUS008WOPQ)
    #
    # A completed 'Ready to close: Yes' run must advance to
    # completed/in_review even when AC evidence was fallback-tainted
    # (read-only test skip, diagnostic 'partial' fallback, etc.). The
    # fallback taint only forces the restore branch for a 'No' verdict
    # (an infra-fallback 'No' is not an explicit model assessment).
    # Genuine infrastructure failures still restore, and a restore of a
    # completed 'Yes' run always prints a visible warning.
    # ------------------------------------------------------------------

    def _run_terminal_lifecycle(self, *, fallback_tainted=False, **ctx_overrides):
        """Run _apply_terminal_lifecycle on a ctx with a stateful runner.

        The runner models a real worklog: ``wl update --status/--stage``
        mutates the item state that subsequent ``wl show`` calls return, so
        the post-update readback verification (WL-0MSVVFBJ2003RRYK)
        observes the applied transition. *fallback_tainted* sets the ctx's
        ``ac_fallback_used`` event so the infra-fallback provenance flag is
        visible to the lifecycle.
        """
        updates = []
        state = {
            "status": ctx_overrides.get("original_status", "open"),
            "stage": ctx_overrides.get("original_stage", "plan_complete"),
        }

        def _runner(cmd):
            cs = " ".join(cmd)
            if "update" in cs:
                updates.append(list(cmd))
                for i, tok in enumerate(cmd):
                    if tok == "--status" and i + 1 < len(cmd):
                        state["status"] = cmd[i + 1]
                    elif tok == "--stage" and i + 1 < len(cmd):
                        state["stage"] = cmd[i + 1]
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            if "show" in cs and "--children" not in cs:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "status": state["status"],
                            "stage": state["stage"],
                        },
                    }),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        ctx = self._make_ctx(_runner)
        if fallback_tainted:
            ctx.ac_fallback_used.set()
        for key, value in ctx_overrides.items():
            setattr(ctx, key, value)
        audit_runner._apply_terminal_lifecycle(ctx)
        return updates

    def test_terminal_lifecycle_yes_advances_when_fallback_tainted(self):
        """A completed 'Yes' run with the fallback flag set still advances to
        completed/in_review (AC1) — fallback-tainted AC evidence must NOT
        block the advance when the overall verdict is 'Yes'."""
        updates = self._run_terminal_lifecycle(
            fallback_tainted=True,
            audit_verdict="yes",
            audit_completed=True,
            original_status="in_progress",
            original_stage="in_progress",
        )
        assert updates, "expected a terminal wl update"
        last = updates[-1]
        assert "TEST-1" in last
        assert "--status" in last and "completed" in last
        assert "--stage" in last and "in_review" in last

    def test_terminal_lifecycle_yes_fallback_tainted_keeps_done(self):
        """A completed 'Yes' run with the fallback flag set on a terminal
        'done' item keeps the done stage (no stage transition)."""
        updates = self._run_terminal_lifecycle(
            fallback_tainted=True,
            audit_verdict="yes",
            audit_completed=True,
            original_status="completed",
            original_stage="done",
        )
        assert updates, "expected a terminal wl update"
        last = updates[-1]
        assert "--status" in last and "completed" in last
        assert "--stage" not in last  # stage stays 'done'

    def test_terminal_lifecycle_script_failure_restores_pre_audit_state(self):
        """A genuine infrastructure failure (script failure) still restores
        the pre-audit state — unchanged behaviour (AC2)."""
        updates = self._run_terminal_lifecycle(
            audit_verdict="yes",
            audit_completed=True,
            script_failure={
                "script_name": "pi (parent AC review)",
                "reason": "model timeout",
            },
            original_status="in_progress",
            original_stage="in_progress",
        )
        assert updates, "expected a terminal wl update"
        last = updates[-1]
        assert "--status" in last and "in_progress" in last
        assert "--stage" in last and "in_progress" in last
        assert "--assignee" in last and "" in last

    def test_terminal_lifecycle_no_still_demotes(self):
        """A 'No' verdict still demotes to open/plan_complete (AC3)."""
        updates = self._run_terminal_lifecycle(
            audit_verdict="no",
            audit_completed=True,
            original_status="completed",
            original_stage="in_review",
        )
        assert updates, "expected a terminal wl update"
        last = updates[-1]
        assert "--status" in last and "open" in last
        assert "--stage" in last and "plan_complete" in last

    def test_terminal_lifecycle_restore_of_completed_yes_warns(self, capsys):
        """Any restore of a completed 'Yes' run prints a visible warning
        (AC4) — never a silent divergence between the persisted report's
        'Ready to close: Yes' and the item's restored pre-audit state."""
        updates = self._run_terminal_lifecycle(
            audit_verdict="yes",
            audit_completed=True,
            script_failure={
                "script_name": "pi (Phase 2 deep analysis)",
                "reason": "provider error",
            },
            original_status="in_progress",
            original_stage="in_progress",
        )
        assert updates, "expected a terminal wl update"
        last = updates[-1]
        assert "--status" in last and "in_progress" in last
        captured = capsys.readouterr()
        assert "Warning" in captured.err
        assert "Yes" in captured.err

class TestWlShowDedup:
    """SA-0MSL1Z7E9005TLBA: no duplicate ``wl show`` of the same item when
    the data is already in hand.

    cmd_issue used to fetch the parent up to twice without ``--children``
    (once inside the freshness gate's fingerprint computation, once for the
    pre-audit status/stage capture) and re-fetch each child inside
    ``_get_child_audit_verdict`` even though ``wl show --children`` already
    returned the child dict (description + updatedAt). With already-fetched
    data passed through (``_check_audit_freshness`` accepts ``work_item``;
    ``_get_child_audit_verdict`` accepts ``child``), a single fetch is
    reused across the freshness gate and the status capture, and per-child
    freshness reuses the in-hand child dict.
    """

    # Never matches a real fingerprint (sha256 hex) → parent audit is stale
    # by the content gate, so the pipeline runs.
    _STALE_FP = "0" * 64
    _HEAD = "a" * 40

    def _make_runner(self, calls, child_audit=None):
        """Recording runner: appends every invocation to *calls*.

        Serves a stale-fingerprint parent audit (content gate says stale →
        the audit pipeline runs), the ``wl show`` parent fetch, a
        ``--children`` fetch with one open child, optional per-child audits,
        and canned git responses for fingerprint/scope computation.
        """
        def _side_effect(cmd):
            calls.append(list(cmd))
            cmd_str = " ".join(cmd)

            if "audit-show" in cmd_str:
                if "CHILD-1" in cmd_str:
                    audit = child_audit or None
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"success": True, "audit": audit}),
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "audit": {
                            "auditedAt": "2026-08-01T00:00:00.000Z",
                            "rawOutput": (
                                f"Ready to close: No\n\n"
                                f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}"
                                f"{self._STALE_FP}\n\n## Summary\nstale"
                            ),
                        },
                    }),
                    stderr="",
                )

            if "update" in cmd_str:
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )

            if "show" in cmd_str and "--children" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": "## Acceptance Criteria\n- AC1: parent criterion",
                            "status": "open",
                            "stage": "plan_complete",
                            "updatedAt": "2026-08-01T00:00:00.000Z",
                        },
                        "children": [{
                            "id": "CHILD-1",
                            "title": "Child 1",
                            "status": "open",
                            "stage": "plan_complete",
                            "updatedAt": "2026-08-01T00:00:00.000Z",
                            "description": "## Acceptance Criteria\n- CAC1: child criterion",
                        }],
                    }),
                    stderr="",
                )

            if "show" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": "## Acceptance Criteria\n- AC1: parent criterion",
                            "status": "open",
                            "stage": "plan_complete",
                            "updatedAt": "2026-08-01T00:00:00.000Z",
                        },
                    }),
                    stderr="",
                )

            # git fingerprint / scope computation (best-effort, empty OK)
            if cmd_str.startswith("git rev-parse"):
                return SimpleNamespace(
                    returncode=0, stdout=self._HEAD + "\n", stderr="",
                )
            if "git status --porcelain" in cmd_str or "git diff --name-only" in cmd_str:
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        return stateful_wl_side_effect(_side_effect)

    def _run_single_child_audit(self, calls, child_audit=None):
        """Run a full cmd_issue for a single-child item; return its rc."""
        runner = self._make_runner(calls, child_audit=child_audit)
        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                return_value={
                    "extracted_text": (
                        '[{"index": 0, "verdict": "met", "evidence": "ok"}]'
                    ),
                    "verdict": "met",
                    "evidence": "ok",
                },
            ),
            mock.patch.object(
                audit_runner, "_assemble_issue_report",
                return_value="Ready to close: Yes\n\n## Summary\nall met",
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
        ):
            return audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=runner,
            )

    def test_parent_show_fetched_once_despite_stale_fingerprint(self):
        """AC1: the parent's ``wl show`` is fetched exactly once even when
        the stale-fingerprint freshness gate must compute the current
        fingerprint (previously a second fetch) and the status capture must
        run (previously a third, when the time gate also fetched)."""
        calls = []
        rc = self._run_single_child_audit(calls)
        assert rc == 0
        parent_shows = [
            c for c in calls if "show" in c and "TEST-1" in c
            and "--children" not in c
            # ``wl ac show`` is the acceptance-criteria table read, not a
            # duplicate ``wl show`` (SA-0MWY747SX001YBR6).
            and "ac" not in c
        ]
        # Exactly one fetch: the pre-audit status capture. The single extra
        # readback is the post-update lifecycle verification
        # (WL-0MSVVFBJ2003RRYK) — a deliberate new fetch that confirms the
        # terminal transition actually applied.
        assert len(parent_shows) == 2, \
            f"expected 2 parent wl shows (capture + lifecycle readback), got {len(parent_shows)}: {parent_shows}"

    def test_child_verdict_reuses_in_hand_child_data(self):
        """AC1: a legacy (fingerprint-less) child audit forces the time
        gate, which used to fetch ``wl show CHILD-1`` for updatedAt; with
        the child dict passed through, no per-child ``wl show`` is issued.
        """
        child_audit = {
            "auditedAt": "2026-08-02T00:00:00.000Z",  # 1 day after updatedAt
            "rawOutput": "Ready to close: Yes\n\n## Summary\nchild audited",
        }
        calls = []
        rc = self._run_single_child_audit(calls, child_audit=child_audit)
        assert rc == 0
        child_shows = [
            c for c in calls if "show" in c and "CHILD-1" in c
            # ``wl ac show`` is the acceptance-criteria table read, not a
            # per-child ``wl show`` (SA-0MWY747SX001YBR6).
            and "ac" not in c
        ]
        assert child_shows == [], \
            f"unexpected per-child wl show: {child_shows}"

class TestExtractJsonObject:
    """Tests for _extract_json_object() used by the project-level audit.

    Covers the parsing helper that wires Pi's summary/recommendation JSON
    object into cmd_project (SA-0MSL1YWOG005QAH8).
    """

    def test_parses_bare_json_object(self):
        """A standalone JSON object is parsed and returned."""
        result = audit_runner._extract_json_object('{"summary": "s", "recommendation": "r"}')
        assert result == {"summary": "s", "recommendation": "r"}

    def test_parses_object_after_analysis_text(self):
        """Analysis text before the JSON object does not block parsing."""
        text = (
            "Here is my analysis of the project state.\n"
            '{"summary": "Model summary", "recommendation": "Model rec"}'
        )
        result = audit_runner._extract_json_object(text)
        assert result == {"summary": "Model summary", "recommendation": "Model rec"}

    def test_parses_object_with_markdown_fence(self):
        """A ```json ... ``` fenced object is parsed (trailing fence ignored)."""
        text = '```json\n{"summary": "s", "recommendation": "r"}\n```'
        result = audit_runner._extract_json_object(text)
        assert result == {"summary": "s", "recommendation": "r"}

    def test_parses_nested_object_with_required_keys(self):
        """With required keys, the outer object wins over nested fragments."""
        text = '{"summary": "s", "meta": {"nested": true}, "recommendation": "r"}'
        result = audit_runner._extract_json_object(
            text, required_keys=("summary", "recommendation")
        )
        assert result["recommendation"] == "r"
        assert result["meta"] == {"nested": True}

    def test_required_keys_skip_incidental_fragment(self):
        """A fragment object before the real response is skipped when keys
        are required (the real object appears later / last)."""
        text = (
            '{"fragment": true} then the response '
            '{"summary": "s", "recommendation": "r"}'
        )
        result = audit_runner._extract_json_object(
            text, required_keys=("summary", "recommendation")
        )
        assert result == {"summary": "s", "recommendation": "r"}

    def test_empty_and_none_return_none(self):
        """Empty or None input yields None (no crash)."""
        assert audit_runner._extract_json_object("") is None
        assert audit_runner._extract_json_object(None) is None

    def test_non_json_text_returns_none(self):
        """Free-form text without a JSON object yields None."""
        assert audit_runner._extract_json_object("no json here at all") is None

    def test_array_without_object_returns_none(self):
        """A JSON array without an object inside yields None."""
        assert audit_runner._extract_json_object("[1, 2, 3]") is None
        assert audit_runner._extract_json_object('"just a string"') is None

class TestFormatScriptFailure:
    """Unit tests for the shared _format_script_failure helper (SA-0MSL1Z67Z001ZO87).

    Both ``cmd_issue`` and ``cmd_project`` delegate their nested
    ``_record_script_failure`` closures to this single module-level
    function, so the reason mapping lives in exactly one place.
    """

    def test_generic_exception_uses_str_reason(self):
        """A generic exception keeps its str() as the reason."""
        result = audit_runner._format_script_failure("pi", RuntimeError("boom"))
        assert result == {
            "script_name": "pi",
            "reason": "boom",
            "stderr": "boom",
        }

    def test_timeout_maps_to_readable_reason(self):
        """TimeoutExpired maps to a readable 'Timeout after Ns' reason."""
        exc = subprocess.TimeoutExpired(cmd=["pi"], timeout=120)
        result = audit_runner._format_script_failure("pi", exc)
        assert result["script_name"] == "pi"
        assert result["reason"] == "Timeout after 120s"
        assert "timed out after 120 seconds" in result["stderr"]

    def test_file_not_found_maps_to_filename(self):
        """FileNotFoundError maps to the missing executable filename."""
        exc = FileNotFoundError(2, "No such file or directory", "pi")
        result = audit_runner._format_script_failure("wl", exc)
        assert result["reason"] == "File not found: pi"

class TestCmdProjectPiOutputWiring:
    """cmd_project uses Pi output when parseable and falls back to local values.

    Acceptance criteria (SA-0MSL1YWOG005QAH8):
    1. No Pi model call is made whose output is discarded.
    2. Existing project-audit output format is preserved when the model path
       is unavailable/fails.
    3. Unit tests cover both the wired path and the fallback path.
    """

    _WORK_ITEMS: ClassVar[list[dict[str, str]]] = [
        {"id": "SA-1", "status": "in_progress"},
        {"id": "SA-2", "status": "blocked"},
        {"id": "SA-3", "status": "completed"},
    ]

    _LOCAL_SUMMARY = (
        "Project-level audit: 1 items in progress, 1 blocked, 1 completed."
    )
    _LOCAL_RECOMMENDATION = "Review blocked items SA-2 to unblock progress."

    def _run_project_capture(self, pi_result, json_mode=True, capsys=None):
        with (
            mock.patch.object(
                audit_runner,
                "_run_wl",
                return_value={"success": True, "workItems": self._WORK_ITEMS},
            ),
            mock.patch.object(
                audit_runner, "_run_wl_projected", return_value=1
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", return_value=pi_result
            ),
        ):
            rc = audit_runner.cmd_project(
                model="test-model", runner=mock.MagicMock(), json_mode=json_mode
            )
        assert rc == 0
        return capsys.readouterr().out

    def test_wired_path_uses_model_summary_and_recommendation(self, capsys):
        """A parseable Pi JSON object drives the project report (wired path)."""
        pi_result = {
            "verdict": "met",
            "evidence": '{"summary": "Model summary", "recommendation": "Model rec"}',
            "extracted_text": '{"summary": "Model summary", "recommendation": "Model rec"}',
        }
        out = self._run_project_capture(pi_result, json_mode=True, capsys=capsys)
        payload = json.loads(out)
        assert payload["summary"] == "Model summary"
        assert payload["recommendation"] == "Model rec"
        assert payload["ready_to_close"] is False

    def test_wired_path_text_report_contains_model_output(self, capsys):
        """Text-mode report embeds the model summary and recommendation."""
        pi_result = {
            "extracted_text": (
                '{"summary": "Model summary", "recommendation": "Model rec"}'
            ),
        }
        out = self._run_project_capture(pi_result, json_mode=False, capsys=capsys)
        assert "Model summary" in out
        assert "Model rec" in out
        assert "Ready to close: No" in out

    def test_fallback_on_pi_runtime_error(self, capsys):
        """Pi failure (RuntimeError) preserves locally computed values."""
        with (
            mock.patch.object(
                audit_runner,
                "_run_wl",
                return_value={"success": True, "workItems": self._WORK_ITEMS},
            ),
            mock.patch.object(
                audit_runner, "_run_wl_projected", return_value=1
            ),
            mock.patch.object(
                audit_runner,
                "_call_pi_and_maybe_log",
                side_effect=RuntimeError("pi binary not found"),
            ),
        ):
            rc = audit_runner.cmd_project(
                model="test-model", runner=mock.MagicMock(), json_mode=True
            )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["summary"] == self._LOCAL_SUMMARY
        assert payload["recommendation"] == self._LOCAL_RECOMMENDATION
        # The recorded failure is surfaced with the mapped reason (AC2).
        assert payload["script_failure"]["script_name"] == "pi (project-level summary)"
        assert payload["script_failure"]["reason"] == "pi binary not found"

    def test_fallback_on_unparseable_pi_output(self, capsys):
        """Unparseable model output preserves locally computed values."""
        pi_result = {"extracted_text": "This is not JSON at all."}
        out = self._run_project_capture(pi_result, json_mode=True, capsys=capsys)
        payload = json.loads(out)
        assert payload["summary"] == self._LOCAL_SUMMARY
        assert payload["recommendation"] == self._LOCAL_RECOMMENDATION

    def test_fallback_on_empty_pi_output(self, capsys):
        """Empty model output (timeout/provider error) preserves local values."""
        pi_result = {"verdict": "unmet", "evidence": "", "extracted_text": ""}
        out = self._run_project_capture(pi_result, json_mode=True, capsys=capsys)
        payload = json.loads(out)
        assert payload["summary"] == self._LOCAL_SUMMARY
        assert payload["recommendation"] == self._LOCAL_RECOMMENDATION

    def test_fallback_on_missing_json_keys(self, capsys):
        """Model JSON missing required keys preserves local values."""
        pi_result = {"extracted_text": '{"summary": "Only a summary here"}'}
        out = self._run_project_capture(pi_result, json_mode=True, capsys=capsys)
        payload = json.loads(out)
        assert payload["summary"] == self._LOCAL_SUMMARY
        assert payload["recommendation"] == self._LOCAL_RECOMMENDATION

class _StallingProcess:
    """Fake Popen whose stdout/stderr are real pipes that never emit output.

    Used by the stall-abort tests (AC4a): a process whose output streams
    stay completely silent while ``poll()`` reports it still running. The
    in-process stall detector must kill it well before the full 1800s
    budget and return a ``_timeout`` verdict.
    """

    def __init__(self):
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        self.stdout = os.fdopen(r1, "rb", buffering=0)
        self.stderr = os.fdopen(r2, "rb", buffering=0)
        self._w1, self._w2 = w1, w2
        self.returncode = None

    def poll(self):
        return None  # never exits

    def kill(self):
        try:
            os.close(self._w1)
            os.close(self._w2)
        except OSError:
            pass

    def communicate(self, timeout=None):
        return "", ""

    def close(self):
        self.stdout.close()
        self.stderr.close()
        for fd in (self._w1, self._w2):
            try:
                os.close(fd)
            except OSError:
                pass

class TestStallAbort:
    """AC4a: a stalled Pi call aborts in-process well before the 1800s budget."""

    def _call_pi_with_stall(self, stall_env: str, effective_timeout: int | None = None) -> tuple[dict, float]:
        proc = _StallingProcess()
        try:
            with mock.patch.object(audit_runner.subprocess, "Popen", return_value=proc), \
                 mock.patch.dict(audit_runner.os.environ, {audit_runner.AUDIT_STALL_TIMEOUT_ENV: stall_env}, clear=False):
                start = time.monotonic()
                kwargs = {"model": "test-model"} if effective_timeout is None else {"model": "test-model", "timeout": effective_timeout}
                result = audit_runner._call_pi("test prompt", **kwargs)
                elapsed = time.monotonic() - start
        finally:
            proc.close()
        return result, elapsed

    def test_stalled_call_aborts_well_before_full_budget(self):
        """A call with no output for the stall threshold aborts in-process.

        With ``AUDIT_STALL_TIMEOUT=1`` the call must return a ``_timeout``
        verdict after ~1s, not after the full 1800s budget.
        """
        result, elapsed = self._call_pi_with_stall("1")
        assert result.get("_timeout") is True
        assert result.get("verdict") == "unmet"
        assert elapsed < 60, f"stalled call took {elapsed:.1f}s; expected abort well before 1800s"
        assert result.get("elapsed_seconds", 0) < 60
        assert "stall" in result.get("evidence", "").lower()

    def test_stall_abort_sets_timeout_marker(self):
        """The stall abort returns the existing ``_timeout`` marker (AC4a)."""
        result, _ = self._call_pi_with_stall("1")
        assert result.get("_timeout") is True
        assert result.get("raw_stdout") is not None

    def test_stall_timeout_env_resolution(self):
        """AUDIT_STALL_TIMEOUT env var is honored; invalid values warn + default."""
        with mock.patch.dict(audit_runner.os.environ, {audit_runner.AUDIT_STALL_TIMEOUT_ENV: "120"}, clear=False):
            assert audit_runner._resolve_stall_timeout() == 120
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            assert audit_runner._resolve_stall_timeout() == 600
        with mock.patch.dict(audit_runner.os.environ, {audit_runner.AUDIT_STALL_TIMEOUT_ENV: "abc"}, clear=False), \
             mock.patch("sys.stderr") as mock_err:
            assert audit_runner._resolve_stall_timeout() == 600
            assert "invalid" in mock_err.write.call_args_list[0][0][0].lower()

class TestChildScreenShortBudget:
    """AC4b: child Phase-1 screens get a short budget; Phase 2 keeps 1800."""

    def _timeout_mock_process(self):
        """Mock Popen whose communicate() raises TimeoutExpired then drains."""
        mock_process = mock.MagicMock()
        timeout_error = subprocess.TimeoutExpired(cmd="pi", timeout=10, output="", stderr="")
        mock_process.communicate.side_effect = [timeout_error, ("", "")]
        return mock_process

    def test_child_screen_uses_short_budget(self):
        """A child Phase-1 screen exceeding its short budget returns a clean timeout verdict.

        The effective per-call budget for a child screen defaults to
        ``_CHILD_SCREEN_TIMEOUT_DEFAULT`` (1080s, derived from measured p95 x
        2 — SA-0MVI3608M0080QLW), never the full Phase-2 budget (2,400s).
        """
        mock_process = self._timeout_mock_process()
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            result = audit_runner._call_pi("test prompt", model="test-model", child_screen=True)
        assert result.get("_timeout") is True
        assert result.get("verdict") == "unmet"
        assert str(audit_runner._CHILD_SCREEN_TIMEOUT_DEFAULT) in result.get("evidence", "")
        assert "1800" not in result.get("evidence", "")

    def test_child_screen_timeout_env_override(self):
        """AUDIT_CHILD_SCREEN_TIMEOUT overrides the default short budget."""
        mock_process = self._timeout_mock_process()
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process), \
             mock.patch.dict(audit_runner.os.environ, {audit_runner.AUDIT_CHILD_SCREEN_TIMEOUT_ENV: "300"}, clear=False):
            result = audit_runner._call_pi("test prompt", model="test-model", child_screen=True)
        assert result.get("_timeout") is True
        assert "300" in result.get("evidence", "")

    def test_phase2_retains_full_phase2_budget(self):
        """Phase 2 (non-child) calls keep the full Phase-2 budget (2,400s)."""
        mock_process = self._timeout_mock_process()
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result.get("_timeout") is True
        assert str(audit_runner.CALL_PI_TIMEOUT) in result.get("evidence", "")

    def test_parent_phase1_screen_uses_right_sized_budget(self):
        """Parent Phase-1 screens use the right-sized screening budget
        (SA-0MVJ3Q662006RDJR) instead of the 1800 s Phase-2 budget."""
        mock_process = self._timeout_mock_process()
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            result = audit_runner._call_pi(
                "test prompt", model="test-model", parent_screen=True
            )
        assert result.get("_timeout") is True
        assert str(audit_runner._PARENT_SCREEN_TIMEOUT_DEFAULT) in result.get(
            "evidence", ""
        )
        assert "1800" not in result.get("evidence", "")

    def test_explicit_timeout_arg_wins_over_short_budget(self):
        """An explicit timeout arg still wins over the child-screen default."""
        mock_process = self._timeout_mock_process()
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            result = audit_runner._call_pi("test prompt", model="test-model", child_screen=True, timeout=3600)
        assert "3600" in result.get("evidence", "")

    def test_child_screen_timeout_constants_defined(self):
        assert audit_runner.AUDIT_CHILD_SCREEN_TIMEOUT_ENV == "AUDIT_CHILD_SCREEN_TIMEOUT"
        # Derived: ceil(measured p95 506 s x safety factor 2) -> 1080 s
        # (SA-0MVI3608M0080QLW). Pinned so an unexplained edit is caught.
        assert audit_runner._CHILD_SCREEN_TIMEOUT_DEFAULT == 1080
        assert audit_runner._CHILD_SCREEN_TIMEOUT_DEFAULT < audit_runner.CALL_PI_TIMEOUT

    def test_phase1_review_child_acs_forwards_child_screen(self):
        """_phase1_review_child_acs passes child_screen=True to _call_pi."""
        child = {
            "id": "CHILD-1",
            "title": "Child Issue",
            "description": "## Acceptance Criteria\n1. AC one\n2. AC two",
        }
        with mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log",
            return_value={"extracted_text": '[{"index": 0, "verdict": "met", "evidence": "ok"}, {"index": 1, "verdict": "met", "evidence": "ok"}]'},
        ) as mock_call, mock.patch.object(audit_runner, "_build_file_scope_manifest", return_value="manifest"):
            audit_runner._phase1_review_child_acs(
                0, child, "test-model", "test-model", "pi", None, None,
                mock.MagicMock(), lambda *a, **k: None,
            )
        _args, kwargs = mock_call.call_args
        assert kwargs.get("child_screen") is True

class TestSlotAwareConcurrency:
    """AC4c: dynamic child-call ceiling from proxy slots; fail-open fallback."""

    def _mock_slot_status(self, available, total):
        return mock.patch.object(
            audit_runner, "_query_slot_status", return_value=(available, total),
        )

    def test_dynamic_ceiling_caps_by_available_slots(self):
        """available=2 → ceiling min(2, max); available=1 → 1; available=0 → 1 floor.

        The ambient environment is cleared so audit-internal parallelism
        variables exported by the audit runner (e.g. ``AUDIT_PARALLELISM=1``
        when the proxy is in ``cheap`` mode) cannot leak in and change the
        configured maximum (SA-0MUERWHED002FNQ4).
        """
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            with self._mock_slot_status(2, 4):
                assert audit_runner._resolve_child_concurrency() == 2
            with self._mock_slot_status(1, 4):
                assert audit_runner._resolve_child_concurrency() == 1
            with self._mock_slot_status(0, 4):
                assert audit_runner._resolve_child_concurrency() == 1  # floor, never 0
            with self._mock_slot_status(8, 8):
                assert audit_runner._resolve_child_concurrency() == 2  # capped by configured max

    def test_fallback_to_static_on_query_failure(self):
        """Query failure (None, None) degrades to the static ceiling (fail-open)."""
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True), \
             self._mock_slot_status(None, None):
            assert audit_runner._resolve_child_concurrency() == 2  # AUDIT_PARALLELISM default
        with mock.patch.dict(audit_runner.os.environ, {audit_runner.AUDIT_PARALLELISM_ENV: "3"}, clear=True), \
             self._mock_slot_status(None, None):
            assert audit_runner._resolve_child_concurrency() == 3

    def test_slot_status_query_parses_endpoint_json(self):
        """_query_slot_status parses the proxy /llama/local/status payload."""
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = b'{"available_slots": 2, "total_slots": 4}'
        mock_resp.__enter__.return_value = mock_resp
        with mock.patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            available, total = audit_runner._query_slot_status(url="http://localhost:8000/llama/local/status")
        assert (available, total) == (2, 4)
        mock_open.assert_called_once()
        _args, kwargs = mock_open.call_args
        assert kwargs.get("timeout") == audit_runner.AUDIT_SLOT_STATUS_TIMEOUT

    def test_slot_status_query_fail_open_on_error(self):
        """A failed/erroring slot query returns (None, None) — never raises."""
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            assert audit_runner._query_slot_status(url="http://localhost:8000/llama/local/status") == (None, None)
        with mock.patch("urllib.request.urlopen", side_effect=Exception("boom")):
            assert audit_runner._query_slot_status(url="http://x") == (None, None)

    def test_slot_status_constants(self):
        assert audit_runner.AUDIT_SLOT_STATUS_URL_ENV == "AUDIT_SLOT_STATUS_URL"
        # The default endpoint is DERIVED from the proxy base URL so the two
        # reference constants can never diverge (SA-0MUV2UBMT008OE2E).
        expected = (
            audit_runner.AUDIT_PROXY_BASE_URL_DEFAULT.rstrip("/")
            + audit_runner.AUDIT_SLOT_STATUS_PATH
        )
        assert audit_runner.AUDIT_SLOT_STATUS_URL_DEFAULT == expected
        assert audit_runner.AUDIT_SLOT_STATUS_URL_DEFAULT.endswith("/llama/local/status")
        assert audit_runner.AUDIT_SLOT_STATUS_TIMEOUT <= 2  # short timeout (1s)

    def test_max_child_concurrency_env(self):
        """AUDIT_MAX_CHILD_CONCURRENCY caps the dynamic ceiling."""
        with mock.patch.dict(audit_runner.os.environ, {audit_runner.AUDIT_MAX_CHILD_CONCURRENCY_ENV: "1"}, clear=False), \
             self._mock_slot_status(4, 4):
            assert audit_runner._resolve_child_concurrency() == 1

class TestSlotStatusEndpointResolution:
    """Slot-status endpoint derives from the proxy base URL (SA-0MUV2UBMT008OE2E).

    Previously ``AUDIT_SLOT_STATUS_URL_DEFAULT`` hard-coded ``localhost:8000``
    while ``AUDIT_PROXY_BASE_URL_DEFAULT`` pointed at ``192.168.0.199:8000``,
    so the slot query always missed the real proxy on the default deployment.
    The default now follows the proxy base URL resolution.
    """

    @staticmethod
    def _mock_status_response(body: bytes = b'{"available_slots": 2, "total_slots": 4}'):
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = body
        mock_resp.__enter__.return_value = mock_resp
        return mock.patch("urllib.request.urlopen", return_value=mock_resp)

    def test_default_derives_from_proxy_base_url(self):
        """The default slot URL is the proxy base URL + the status path."""
        expected = (
            audit_runner.AUDIT_PROXY_BASE_URL_DEFAULT.rstrip("/")
            + audit_runner.AUDIT_SLOT_STATUS_PATH
        )
        assert audit_runner.AUDIT_SLOT_STATUS_URL_DEFAULT == expected
        assert audit_runner._default_slot_status_url() == expected

    def test_query_defaults_to_proxy_base_url_when_no_env(self):
        """No env overrides → the query targets the proxy default host."""
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True), \
             self._mock_status_response() as mock_open:
            audit_runner._query_slot_status()
        assert mock_open.call_args[0][0] == audit_runner.AUDIT_SLOT_STATUS_URL_DEFAULT

    def test_query_uses_proxy_base_url_env(self):
        """AUDIT_PROXY_BASE_URL drives the slot default when the slot URL is unset."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PROXY_BASE_URL_ENV: "http://alt:9000"},
            clear=True,
        ), self._mock_status_response() as mock_open:
            audit_runner._query_slot_status()
        assert mock_open.call_args[0][0] == "http://alt:9000/llama/local/status"

    def test_slot_url_env_takes_precedence_over_proxy_base_url(self):
        """AUDIT_SLOT_STATUS_URL is used verbatim, ignoring the proxy base URL."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {
                audit_runner.AUDIT_PROXY_BASE_URL_ENV: "http://alt:9000",
                audit_runner.AUDIT_SLOT_STATUS_URL_ENV: "http://override:7000/custom/status",
            },
            clear=True,
        ), self._mock_status_response() as mock_open:
            audit_runner._query_slot_status()
        assert mock_open.call_args[0][0] == "http://override:7000/custom/status"

    def test_explicit_url_param_wins_over_everything(self):
        """The explicit ``url`` argument is highest precedence."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {
                audit_runner.AUDIT_PROXY_BASE_URL_ENV: "http://alt:9000",
                audit_runner.AUDIT_SLOT_STATUS_URL_ENV: "http://override:7000/custom/status",
            },
            clear=True,
        ), self._mock_status_response() as mock_open:
            audit_runner._query_slot_status(url="http://explicit:1/status")
        assert mock_open.call_args[0][0] == "http://explicit:1/status"


class TestProxyModeSerialization:
    """Proxy cheap-mode detection + per-run serialization (SA-0MSN04X2S006ONH0).

    The runner queries ``GET <base>/admin/mode`` at start (fail-open, ~3 s
    timeout, read-only) and, when the mode is exactly ``"cheap"``, forces
    ``AUDIT_PARALLELISM=1`` and ``AUDIT_MAX_CONCURRENCY=1`` for this run.
    """

    @staticmethod
    def _mock_mode_response(body: str, status: int = 200):
        mock_resp = mock.MagicMock()
        mock_resp.status = status
        mock_resp.read.return_value = body.encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        return mock.patch("urllib.request.urlopen", return_value=mock_resp)

    def test_proxy_mode_constants(self):
        assert audit_runner.AUDIT_PROXY_BASE_URL_ENV == "AUDIT_PROXY_BASE_URL"
        assert audit_runner.AUDIT_PROXY_BASE_URL_DEFAULT == "http://192.168.0.199:8000"
        assert audit_runner.AUDIT_PROXY_MODE_TIMEOUT <= 3  # short timeout (~3s)

    def test_query_proxy_mode_parses_json(self):
        """GET <base>/admin/mode JSON mode field is parsed."""
        with self._mock_mode_response('{"mode": "fast"}') as mock_open:
            mode = audit_runner._query_proxy_mode("http://proxy:8000")
        assert mode == "fast"
        _args, kwargs = mock_open.call_args
        assert _args[0] == "http://proxy:8000/admin/mode"
        assert kwargs.get("timeout") == audit_runner.AUDIT_PROXY_MODE_TIMEOUT

    def test_query_proxy_mode_cheap(self):
        """Mode 'cheap' is returned as-is."""
        with self._mock_mode_response('{"mode": "cheap"}'):
            assert audit_runner._query_proxy_mode("http://proxy:8000") == "cheap"

    def test_query_proxy_mode_uses_env_base_url(self):
        """AUDIT_PROXY_BASE_URL env overrides the default base URL."""
        with mock.patch.dict(
            audit_runner.os.environ,
            {audit_runner.AUDIT_PROXY_BASE_URL_ENV: "http://alt:9000"},
            clear=False,
        ), self._mock_mode_response('{"mode": "fast"}') as mock_open:
            assert audit_runner._query_proxy_mode() == "fast"
        assert mock_open.call_args[0][0] == "http://alt:9000/admin/mode"

    def test_query_proxy_mode_fail_open_on_network_error(self):
        """Unreachable/timeout/error → None (never raises)."""
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            assert audit_runner._query_proxy_mode("http://x") is None
        with mock.patch("urllib.request.urlopen", side_effect=Exception("boom")):
            assert audit_runner._query_proxy_mode("http://x") is None

    def test_query_proxy_mode_non_200_returns_none(self):
        """A non-200 response is treated as a failed query (fail-open)."""
        with self._mock_mode_response("oops", status=503):
            assert audit_runner._query_proxy_mode("http://x") is None

    def test_query_proxy_mode_unparseable_returns_none(self):
        """Non-JSON body → None."""
        with self._mock_mode_response("not-json"):
            assert audit_runner._query_proxy_mode("http://x") is None

    def test_query_proxy_mode_missing_mode_field_returns_none(self):
        """JSON without a 'mode' string field → None."""
        with self._mock_mode_response('{"other": 1}'):
            assert audit_runner._query_proxy_mode("http://x") is None
        with self._mock_mode_response('{"mode": 5}'):
            assert audit_runner._query_proxy_mode("http://x") is None

    @staticmethod
    def _mock_slot(available, total):
        return mock.patch.object(
            audit_runner, "_query_slot_status", return_value=(available, total),
        )

    def test_apply_serialization_cheap_saturated_serializes(self, capsys):
        """Cheap + no explicit request + no free second slot → serialized."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="cheap"), \
             self._mock_slot(1, 3), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.os.environ[audit_runner.AUDIT_PARALLELISM_ENV] == "1"
            assert audit_runner.os.environ[audit_runner.ENV_MAX_WORKERS] == "1"
        err = capsys.readouterr().err
        assert "cheap" in err
        assert "AUDIT_PARALLELISM=1" in err

    def test_apply_serialization_cheap_explicit_legacy_override_preserved(self, capsys):
        """AC1: an explicit AUDIT_PHASE2_PARALLELISM=2 is authoritative in cheap mode."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="cheap"), \
             self._mock_slot(1, 3), \
             mock.patch.dict(
                 audit_runner.os.environ,
                 {audit_runner.AUDIT_PHASE2_PARALLELISM_ENV_LEGACY: "2"},
                 clear=True,
             ):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.AUDIT_PARALLELISM_ENV not in audit_runner.os.environ
            assert audit_runner.os.environ.get(audit_runner.ENV_MAX_WORKERS) != "1"
            assert audit_runner._resolve_parallelism() == 2
        assert "explicit" in capsys.readouterr().err.lower()

    def test_apply_serialization_cheap_explicit_new_name_preserved(self):
        """AC1: an explicit AUDIT_PARALLELISM=2 is authoritative in cheap mode."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="cheap"), \
             self._mock_slot(1, 3), \
             mock.patch.dict(
                 audit_runner.os.environ,
                 {audit_runner.AUDIT_PARALLELISM_ENV: "2"},
                 clear=True,
             ):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.os.environ[audit_runner.AUDIT_PARALLELISM_ENV] == "2"
            assert audit_runner._resolve_parallelism() == 2

    def test_apply_serialization_cheap_free_slot_skips_serialization(self, capsys):
        """AC2/AC3: a genuinely free second slot keeps cheap mode parallel."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="cheap"), \
             self._mock_slot(2, 3), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.AUDIT_PARALLELISM_ENV not in audit_runner.os.environ
            assert audit_runner.ENV_MAX_WORKERS not in audit_runner.os.environ
            # Slot-aware ceiling reaches 2 in cheap mode (AC3).
            assert audit_runner._resolve_child_concurrency() == 2
        assert "free" in capsys.readouterr().err.lower()

    def test_apply_serialization_cheap_slot_query_failure_fail_open(self, capsys):
        """AC4: a failed slot query leaves the static ceiling unchanged (fail-open)."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="cheap"), \
             self._mock_slot(None, None), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            # Must not raise, stall, or abort.
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.AUDIT_PARALLELISM_ENV not in audit_runner.os.environ
            assert audit_runner.ENV_MAX_WORKERS not in audit_runner.os.environ
            assert audit_runner._resolve_parallelism() == audit_runner._PARALLELISM_DEFAULT
        assert capsys.readouterr().err != ""

    def test_apply_serialization_cheap_invalid_explicit_ignored(self):
        """An invalid explicit value is ignored → a saturated cheap run serializes."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="cheap"), \
             self._mock_slot(0, 3), \
             mock.patch.dict(
                 audit_runner.os.environ,
                 {audit_runner.AUDIT_PARALLELISM_ENV: "banana"},
                 clear=True,
             ):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.os.environ[audit_runner.AUDIT_PARALLELISM_ENV] == "1"
            assert audit_runner.os.environ[audit_runner.ENV_MAX_WORKERS] == "1"

    def test_apply_serialization_fast_leaves_env_unchanged(self, capsys):
        """Mode 'fast' → no env mutation, no log output."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value="fast"), \
             mock.patch.dict(
                 audit_runner.os.environ,
                 {audit_runner.AUDIT_PARALLELISM_ENV: "2", audit_runner.ENV_MAX_WORKERS: "5"},
                 clear=True,
             ):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.os.environ[audit_runner.AUDIT_PARALLELISM_ENV] == "2"
            assert audit_runner.os.environ[audit_runner.ENV_MAX_WORKERS] == "5"
            captured = capsys.readouterr()
            assert captured.out == ""
            assert captured.err == ""

    def test_apply_serialization_failure_fail_open_warns(self, capsys):
        """Query failure → no env mutation + warning logged (fail-open)."""
        with mock.patch.object(audit_runner, "_query_proxy_mode", return_value=None), \
             mock.patch.dict(
                 audit_runner.os.environ,
                 {audit_runner.AUDIT_PARALLELISM_ENV: "2", audit_runner.ENV_MAX_WORKERS: "5"},
                 clear=True,
             ):
            audit_runner._apply_proxy_mode_serialization()
            assert audit_runner.os.environ[audit_runner.AUDIT_PARALLELISM_ENV] == "2"
            assert audit_runner.os.environ[audit_runner.ENV_MAX_WORKERS] == "5"
            assert "Warning" in capsys.readouterr().err

class TestStallAndBudgetRegression:
    """AC5: healthy audits complete unchanged with the new knobs."""

    def test_healthy_call_with_default_stall_detection(self):
        """A healthy call producing output promptly is unaffected by stall detection."""
        mock_process = mock.MagicMock()
        inner = json.dumps({"verdict": "met", "evidence": "ok"})
        stdout_text = json.dumps({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_end", "content": inner},
        })
        mock_process.communicate.return_value = (stdout_text, "")
        mock_process.returncode = 0
        with mock.patch.object(audit_runner.subprocess, "Popen", return_value=mock_process), \
             mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            result = audit_runner._call_pi("test prompt", model="test-model")
        assert result.get("verdict") == "met"
        assert result.get("_timeout") is None

    def test_full_budget_still_available_for_phase2(self):
        """Phase 2 calls (no child_screen) still resolve to the data-derived
        ``CALL_PI_TIMEOUT`` (2,400 s — WL-0MW32YZP7005LZ5B), while screens keep
        their 1080 s budget."""
        assert audit_runner.CALL_PI_TIMEOUT == 2400
        with mock.patch.dict(audit_runner.os.environ, {}, clear=True):
            assert audit_runner._resolve_call_timeout(None, child_screen=False) == audit_runner.CALL_PI_TIMEOUT
            assert audit_runner._resolve_call_timeout(None, child_screen=True) == audit_runner._CHILD_SCREEN_TIMEOUT_DEFAULT

