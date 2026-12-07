"""Phase 2 prompt-size measurement contract (SA-0MWXYCCMR008H8V8, C1).

Red-first pin of the prompt-size capture contract for the 2026-11-24
large-parent Phase 2 failure. The tests drive the **production**
prompt-construction path (``_run_phase2_deep_analysis``) with the offline
large-parent fixture and the **production** measurement/transport path
(``_call_pi`` / ``_call_pi_and_maybe_log``); no prompt text is copied or
assembled here.

Measurement contract (implemented by C3, SA-0MWXYCEU800148UB)::

    prompt_bytes      = len(prompt.encode("utf-8"))
    prompt_tokens_est = ceil(prompt_bytes / 4)   # ~4 bytes/token

The measured fields are attached to the call result dict, appended to the
per-call timing line (``prompt_bytes=<n> prompt_tokens_est=<n>``) and recorded
in the debug-log entry — on the success path **and** on a provider-error path
whose stream carries no ``agent_end`` usage block (so the failing prompt size
is never lost).
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.fixtures.large_parent_phase2 import (
    AC_COUNT,
    AC_TEXTS,
    CHILD_COUNT,
    DESCRIPTION_TARGET_BYTES,
    PARENT_ID,
    build_large_parent_phase2_fixture,
    capture_parent_phase2_prompt,
    estimate_prompt_tokens,
    measure_prompt,
    offline_runner,
)


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic tests."""
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield


@pytest.fixture()
def large_parent_fixture() -> dict:
    return build_large_parent_phase2_fixture()


@pytest.fixture()
def captured_prompt(large_parent_fixture) -> str:
    return capture_parent_phase2_prompt(large_parent_fixture)


def _valid_stream() -> str:
    """A successful agent_end carrying a usage block."""
    return json.dumps({
        "type": "agent_end",
        "messages": [{
            "role": "assistant",
            "content": "[]",
            "usage": {"input": 8517, "output": 12},
        }],
    })


def _provider_error_stream(message: str = "boom") -> str:
    """A provider error with **no** usage block (the failing stream shape)."""
    return json.dumps({
        "type": "agent_end",
        "messages": [{
            "role": "assistant",
            "stopReason": "error",
            "errorMessage": message,
        }],
    })


def _offline_subprocess_run(cmd, *_args, **_kwargs):
    """Kwarg-tolerant stand-in for ``subprocess.run`` on the transport path.

    The production prompts are assembled from the offline ``runner`` fixture,
    but scope validation and same-repository probes call ``subprocess.run``
    directly. Pinning it to :func:`offline_runner` keeps every git probe
    hermetic, so the ``Popen`` transport mock below is never re-entered from
    inside ``subprocess.run`` (a ``ValueError`` unpacking the mocked
    ``communicate``).
    """
    return offline_runner(cmd)


def _run_call_pi(prompt: str, *, stream: str, max_retries: int = 0) -> dict:
    """Run the production ``_call_pi`` against a mocked pi subprocess."""
    process = mock.MagicMock()
    process.communicate.return_value = (stream, "")
    with mock.patch.object(
        audit_runner.subprocess, "Popen", return_value=process
    ), mock.patch.object(audit_runner.time, "sleep"):
        return audit_runner._call_pi(
            prompt, model="test-model", max_retries=max_retries,
        )


# ---------------------------------------------------------------------------
# AC1 — deterministic fixture drives the production prompt-construction path
# ---------------------------------------------------------------------------


class TestLargeParentFixtureShape:
    def test_fixture_represents_the_failing_large_parent_shape(self, large_parent_fixture):
        issue = large_parent_fixture["issue"]
        description = issue["description"]
        children = large_parent_fixture["children"]
        ac_results = large_parent_fixture["ac_results"]

        assert issue["id"] == PARENT_ID
        assert len(description.encode("utf-8")) >= DESCRIPTION_TARGET_BYTES
        assert len(ac_results) == AC_COUNT >= 9
        assert len(children) == CHILD_COUNT >= 14

        # Every child is closed and carries a persisted-audit marker, the
        # incident shape (14 completed/done children reused by the parent).
        for child in children:
            assert child["status"] == "completed"
            assert child["stage"] == "done"
            assert child["child_audit_ready"] is True
            assert child["reused_from"] == child["id"]
            assert child["ac_results"]

        # The incident-sized persisted audit report fills production's bounded
        # WORK ITEM EVIDENCE block.
        assert (
            len(large_parent_fixture["comments"][0]["comment"])
            >= audit_runner._WORK_ITEM_EVIDENCE_MAX_CHARS
        )

    def test_fixture_is_deterministic(self, large_parent_fixture):
        rebuilt = build_large_parent_phase2_fixture()

        assert rebuilt["issue"] == large_parent_fixture["issue"]
        assert rebuilt["ac_results"] == large_parent_fixture["ac_results"]
        assert rebuilt["children"] == large_parent_fixture["children"]
        assert rebuilt["comments"] == large_parent_fixture["comments"]
        assert rebuilt["recorded_prompt_size"] == (
            large_parent_fixture["recorded_prompt_size"]
        )

    def test_production_prompt_carries_the_fixture_shape(self, captured_prompt):
        """The captured prompt is built by production, not by the test."""
        assert captured_prompt.startswith(
            "[READ-ONLY AUDIT] [PHASE 2 — DEEP CODE ANALYSIS]"
        )
        # All 9 acceptance criteria reach the model (JSON-escaped by the
        # production prompt's ``json.dumps``).
        for ac in AC_TEXTS:
            assert json.dumps(ac)[1:-1] in captured_prompt
        # The Key Files manifest and the persisted audit evidence block are
        # both spliced in by production prompt assembly.
        assert "Key Files (from the work item):" in captured_prompt
        assert "skill/audit/scripts/audit_runner.py" in captured_prompt
        assert "WORK ITEM EVIDENCE" in captured_prompt
        assert "Audit Report" in captured_prompt


# ---------------------------------------------------------------------------
# AC2 — the measured prompt size is captured on the success path
# ---------------------------------------------------------------------------


class TestPromptSizeCapturedOnSuccess:
    def test_call_result_carries_measured_prompt_size(self, captured_prompt):
        result = _run_call_pi(captured_prompt, stream=_valid_stream())

        prompt_bytes = len(captured_prompt.encode("utf-8"))
        assert result["prompt_bytes"] == prompt_bytes
        assert result["prompt_tokens_est"] == estimate_prompt_tokens(prompt_bytes)
        # The existing stream-derived measurement is untouched.
        assert result["input_tokens"] == 8517

    def test_timing_line_reports_measured_prompt_size(self, captured_prompt, capsys):
        process = mock.MagicMock()
        process.communicate.return_value = (_valid_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ), mock.patch.object(
            audit_runner, "_write_debug_log"
        ), mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_LGP.jsonl"),
        ):
            audit_runner._call_pi_and_maybe_log(
                PARENT_ID, "phase2_deep", captured_prompt,
                model="test-model",
            )

        timing = capsys.readouterr().err
        prompt_bytes = len(captured_prompt.encode("utf-8"))
        assert f"prompt_bytes={prompt_bytes}" in timing
        assert (
            f"prompt_tokens_est={estimate_prompt_tokens(prompt_bytes)}" in timing
        )

    def test_debug_entry_carries_measured_prompt_size(self, captured_prompt):
        process = mock.MagicMock()
        process.communicate.return_value = (_valid_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ), mock.patch.object(
            audit_runner, "_write_debug_log"
        ) as write, mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_LGP.jsonl"),
        ):
            audit_runner._call_pi_and_maybe_log(
                PARENT_ID, "phase2_deep", captured_prompt,
                model="test-model",
            )

        entry = write.call_args[0][1]
        prompt_bytes = len(captured_prompt.encode("utf-8"))
        assert entry["prompt_bytes"] == prompt_bytes
        assert entry["prompt_tokens_est"] == estimate_prompt_tokens(prompt_bytes)


# ---------------------------------------------------------------------------
# AC3 — the measured prompt size survives a provider error with no usage
# ---------------------------------------------------------------------------


class TestPromptSizeCapturedOnProviderError:
    def test_call_result_carries_measured_prompt_size_on_provider_error(
        self, captured_prompt,
    ):
        result = _run_call_pi(
            captured_prompt, stream=_provider_error_stream(), max_retries=1,
        )

        assert result.get("_provider_error") is True
        # The failing stream carries no agent_end usage block, so the
        # stream-derived measurement is necessarily absent ...
        assert "input_tokens" not in result
        # ... but the pre-launch measurement is still recorded.
        prompt_bytes = len(captured_prompt.encode("utf-8"))
        assert result["prompt_bytes"] == prompt_bytes
        assert result["prompt_tokens_est"] == estimate_prompt_tokens(prompt_bytes)

    def test_failing_phase2_call_keeps_prompt_size_in_timing_and_debug_log(
        self, large_parent_fixture, capsys,
    ):
        process = mock.MagicMock()
        process.communicate.return_value = (_provider_error_stream(), "")
        # The per-call transport mock patches ``subprocess.Popen`` globally, so
        # it also intercepts the ``subprocess.run`` used by FILE SCOPE
        # validation when a leaked ``_ACTIVE_AUDIT_ROOT`` makes the run look
        # like an in-progress audit. A direct caller is outside a run, so pin
        # that contract (``None``) and keep this test deterministic.
        with mock.patch.object(
            audit_runner, "_ACTIVE_AUDIT_ROOT", None,
        ), mock.patch.object(
            audit_runner.subprocess, "run", _offline_subprocess_run
        ), mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ), mock.patch.object(
            audit_runner.time, "sleep"
        ), mock.patch.object(
            audit_runner, "_write_debug_log"
        ) as write, mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_LGP.jsonl"),
        ):
            _acs, _children, completed = audit_runner._run_phase2_deep_analysis(
                large_parent_fixture["issue"],
                large_parent_fixture["ac_results"],
                large_parent_fixture["children"],
                "test-model",
                runner=offline_runner,
                comments=large_parent_fixture["comments"],
            )

        # The failing call still degrades the ACs (existing behaviour).
        assert completed is False

        prompt = capture_parent_phase2_prompt(large_parent_fixture)
        prompt_bytes = len(prompt.encode("utf-8"))
        recorded = large_parent_fixture["recorded_prompt_size"]
        assert recorded["prompt_bytes"] == prompt_bytes

        timing = capsys.readouterr().err
        assert f"prompt_bytes={prompt_bytes}" in timing
        entry = write.call_args[0][1]
        assert entry["reason"] == "provider_error"
        assert entry["prompt_bytes"] == prompt_bytes
        assert entry["prompt_tokens_est"] == recorded["prompt_tokens_est"]


# ---------------------------------------------------------------------------
# AC5 — the failing prompt's measured size is recorded by the fixture
# ---------------------------------------------------------------------------


class TestRecordedFailingPromptSize:
    def test_fixture_records_the_measured_prompt_size(self, large_parent_fixture):
        recorded = large_parent_fixture["recorded_prompt_size"]
        prompt = capture_parent_phase2_prompt(large_parent_fixture)

        assert recorded == measure_prompt(prompt)
        # The recorded size is derived from the fixture's production prompt,
        # not a hardcoded guess.
        assert recorded["prompt_bytes"] == len(prompt.encode("utf-8"))
        assert recorded["prompt_tokens_est"] == estimate_prompt_tokens(
            recorded["prompt_bytes"]
        )
        # The incident prompt is materially large; pin the shape so a future
        # prompt-shrink regression is visible without a live provider.
        assert recorded["prompt_bytes"] >= 12_000
        assert recorded["prompt_tokens_est"] >= 3_000


# ---------------------------------------------------------------------------
# AC1/AC2 — end-to-end prompt + evidence contract on the large-parent fixture
# ---------------------------------------------------------------------------


class TestEndToEndPromptEvidenceContract:
    """Pin the whole failing path, not just its isolated pieces.

    A provider error on the large-parent Phase 2 call must (a) record the
    measured prompt size **and** (b) surface a size-aware ``context_overflow``
    diagnosis in the degraded AC evidence — never the capacity-only
    remediation. This is the CI regression guard for the 2026-11-24 incident:
    reverting the size-aware diagnostic to capacity-only, or dropping the
    prompt-size measurement, fails these tests.
    """

    #: The capacity-only clause an oversized prompt must never receive.
    _CAPACITY_ONLY_CLAUSE = "set AUDIT_MAX_CONCURRENCY=1"

    def _run_failing_phase2(self, large_parent_fixture):
        """Drive the production Phase 2 path against a provider-error stream."""
        process = mock.MagicMock()
        process.communicate.return_value = (_provider_error_stream(), "")
        # The per-call transport mock patches ``subprocess.Popen`` globally, so
        # it also intercepts the ``subprocess.run`` used by FILE SCOPE
        # validation when a leaked ``_ACTIVE_AUDIT_ROOT`` makes the run look
        # like an in-progress audit. A direct caller is outside a run, so pin
        # that contract (``None``) and keep this test deterministic.
        with mock.patch.object(
            audit_runner, "_ACTIVE_AUDIT_ROOT", None,
        ), mock.patch.object(
            audit_runner.subprocess, "run", _offline_subprocess_run
        ), mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ), mock.patch.object(
            audit_runner.time, "sleep"
        ), mock.patch.object(
            audit_runner, "_write_debug_log"
        ), mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_LGP.jsonl"),
        ):
            return audit_runner._run_phase2_deep_analysis(
                large_parent_fixture["issue"],
                large_parent_fixture["ac_results"],
                large_parent_fixture["children"],
                "test-model",
                runner=offline_runner,
                comments=large_parent_fixture["comments"],
            )

    def test_failing_phase2_degrades_every_ac_to_partial(self, large_parent_fixture):
        """The chosen behaviour: explicit degradation, never stale verdicts."""
        ac_results, _children, completed = self._run_failing_phase2(
            large_parent_fixture,
        )

        assert completed is False
        assert len(ac_results) == AC_COUNT
        for ac in ac_results:
            assert ac["verdict"] == "partial"

    def test_failing_phase2_evidence_records_the_measured_prompt_size(
        self, large_parent_fixture,
    ):
        """The evidence carries the size measured from the production prompt."""
        recorded = large_parent_fixture["recorded_prompt_size"]
        ac_results, _children, _completed = self._run_failing_phase2(
            large_parent_fixture,
        )

        evidence = ac_results[0]["evidence"]
        assert (
            f"Prompt size: {recorded['prompt_bytes']} bytes "
            f"(~{recorded['prompt_tokens_est']} estimated tokens)."
            in evidence
        )

    def test_failing_phase2_evidence_is_size_aware_not_capacity_only(
        self, large_parent_fixture,
    ):
        """Reverting the diagnostic to capacity-only must break this test."""
        ac_results, _children, _completed = self._run_failing_phase2(
            large_parent_fixture,
        )

        evidence = ac_results[0]["evidence"]
        # The diagnosis names the size cause ...
        assert "context_overflow" in evidence
        # ... and gives size-reduction recovery guidance ...
        assert "reduce the request size" in evidence
        # ... never the capacity-only clause that a size problem cannot fix.
        assert self._CAPACITY_ONLY_CLAUSE not in evidence
