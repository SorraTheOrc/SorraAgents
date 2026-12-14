#!/usr/bin/env python3
"""Provider-error reporting tests (SA-0MU32TFKB0012ALC, R6).

Verifies that provider errors are distinguished from parse failures in debug
entries and reports, that retry provenance is retained across the retry loop
(including a provider error that succeeds on retry), and that a per-run
provider-error count is surfaced.

All tests run offline.
"""  # noqa: EXE001
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.fixtures.large_parent_phase2 import (
    AC_TEXTS,
    build_large_parent_phase2_fixture,
    capture_parent_phase2_prompt,
)


def _provider_error_stream(message: str = "boom") -> str:
    return json.dumps({
        "type": "agent_end",
        "messages": [{"role": "assistant", "stopReason": "error",
                       "errorMessage": message}],
    })


def _valid_stream() -> str:
    return json.dumps({
        "type": "agent_end",
        "messages": [{"role": "assistant",
                      "content": '{"verdict": "met", "evidence": "x.py:1"}'}],
    })


class TestProviderErrorRetryProvenance:
    def test_terminal_provider_error_records_attempts(self):
        process = mock.MagicMock()
        process.communicate.return_value = (_provider_error_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", return_value=process
        ) as popen:
            result = audit_runner._call_pi("prompt", model="m", max_retries=1)
        assert popen.call_count == 2
        assert result.get("_provider_error") is True
        assert result.get("_provider_error_attempts") == 2
        assert result.get("_provider_error_retried") is True

    def test_provider_error_succeeds_on_retry_keeps_provenance(self):
        """AC3: a provider error that succeeds on retry is distinguishable."""
        first = mock.MagicMock()
        first.communicate.return_value = (_provider_error_stream(), "")
        second = mock.MagicMock()
        second.communicate.return_value = (_valid_stream(), "")
        with mock.patch.object(
            audit_runner.subprocess, "Popen", side_effect=[first, second]
        ):
            result = audit_runner._call_pi("prompt", model="m", max_retries=1)
        assert result.get("_provider_error") is not True
        assert result.get("_provider_error_retried") is True
        assert result.get("_provider_error_attempts") == 2


class TestProviderErrorDebugEntry:
    def test_debug_entry_distinguishes_provider_from_parse(self):
        provider = {
            "verdict": "unmet", "evidence": "Pi provider error: boom.",
            "raw_stdout": "stream", "raw_stderr": "",
            "_provider_error": True, "_provider_error_message": "boom",
            "_provider_error_attempts": 2, "_provider_error_retried": True,
            "elapsed_seconds": 1.0,
        }
        with mock.patch.object(
            audit_runner, "_call_pi", return_value=provider
        ), mock.patch.object(
            audit_runner, "_write_debug_log"
        ) as write, mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_SA-X.jsonl"),
        ):
            audit_runner._call_pi_and_maybe_log("SA-X", "parent", "prompt")

        entry = write.call_args[0][1]
        assert entry["reason"] == "provider_error"
        assert entry["parse_ok"] is None
        assert entry["provider_error"] == "boom"
        assert entry["provider_error_retried"] is True
        assert entry["provider_error_attempts"] == 2

    def test_parse_failure_entry_has_no_provider_provenance(self):
        parse_fail = {
            "raw_stdout": "stream", "extracted_text": "no json here",
            "elapsed_seconds": 1.0,
        }
        with mock.patch.object(
            audit_runner, "_call_pi", return_value=parse_fail
        ), mock.patch.object(
            audit_runner, "_write_debug_log"
        ) as write, mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_SA-X.jsonl"),
        ):
            audit_runner._call_pi_and_maybe_log(
                "SA-X", "parent", "prompt", json_expected=True,
            )
        entry = write.call_args[0][1]
        assert entry["reason"] == "parse_failure"
        assert entry["provider_error_retried"] is None


class TestProviderErrorCounts:
    def test_issue_json_reports_provider_error_count(self):
        acs = [
            {"text": "AC one", "verdict": "met", "evidence": "x.py:1"},
            {"text": "AC two", "verdict": "partial",
             "evidence": "Pi provider error: boom. Phase: Phase 2 deep analysis."},
            {"text": "AC three", "verdict": "partial",
             "evidence": "Pi model output could not be parsed."},
        ]
        payload = audit_runner._build_issue_json({"id": "SA-1"}, acs, [])
        assert payload["provider_error_count"] == 1

    def test_report_surfaces_provider_errors_distinctly(self):
        acs = [
            {"text": "AC two", "verdict": "partial",
             "evidence": "Pi provider error: boom. Phase: Phase 2 deep analysis."},
        ]
        report = audit_runner._assemble_issue_report({"id": "SA-1"}, acs, [])
        assert "Provider errors: 1 acceptance criteria" in report
        assert "distinct from a JSON parse failure" in report


def _connection_error_stream() -> str:
    """A provider stream whose assistant message ends in a connection error."""
    return _provider_error_stream("Connection error.")


def _valid_array_stream() -> str:
    """A provider stream whose assistant content is a valid verdict array."""
    return json.dumps({
        "type": "agent_end",
        "messages": [{"role": "assistant", "content": json.dumps([
            {"index": 0, "verdict": "met", "evidence": "x.py:1"},
        ])}],
    })


def _make_processes(outputs):
    """Return one mock Popen process per (stdout, stderr) tuple in *outputs*."""
    procs = []
    for stdout, stderr in outputs:
        proc = mock.MagicMock()
        proc.communicate.return_value = (stdout, stderr)
        procs.append(proc)
    return procs


def _summary_key(line, key):
    """Extract ``<key>=<value>`` from a reliability summary line."""
    for part in line.split():
        if part.startswith(f"{key}="):
            return part.split("=", 1)[1]
    return None


class TestBoundedSlotAwareProviderRecovery:
    """AC1: a transient connection error that recovers on retry yields
    ``parse_ok > 0`` for Phase 2 and the verdict re-ask."""

    def setup_method(self):
        audit_runner._rel_reset()

    def test_phase2_connection_error_recovers_with_parse_ok(self):
        with mock.patch.object(
            audit_runner.subprocess, "Popen",
            side_effect=_make_processes([
                (_connection_error_stream(), ""),
                (_valid_array_stream(), ""),
            ]),
        ), mock.patch.object(audit_runner, "_write_debug_log"), mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_SA-X.jsonl"),
        ):
            result = audit_runner._call_pi_and_maybe_log(
                "SA-X", "phase2_deep", "prompt", json_expected=True,
                max_retries=1,
            )
        assert result.get("_provider_error") is not True
        assert result.get("_provider_error_retried") is True
        snap = audit_runner._rel_snapshot()
        assert snap["parse_ok"] == 1
        assert snap["provider_errors"] == 0

    def test_verdict_reask_connection_error_recovers(self):
        with mock.patch.object(
            audit_runner.subprocess, "Popen",
            side_effect=_make_processes([
                (_connection_error_stream(), ""),
                (_valid_array_stream(), ""),
            ]),
        ), mock.patch.object(audit_runner, "_write_debug_log"), mock.patch.object(
            audit_runner, "_default_debug_log_path",
            return_value=Path("/tmp/audit_debug_SA-X.jsonl"),
        ):
            batch = audit_runner._reask_json_array_once(
                "SA-X", "plan", "pi", None, None, "criteria",
            )
        assert batch is not None
        assert batch[0]["index"] == 0
        snap = audit_runner._rel_snapshot()
        assert snap["parse_ok"] == 1
        assert snap["verdict_reasks"] == 1


class TestProviderErrorEvidenceActionable:
    """AC2: exhausted provider errors name the provider, phase, attempts,
    elapsed seconds and remediation — never a bare 'Connection error.' line."""

    def test_exhausted_connection_error_evidence_is_actionable(self):
        with mock.patch.object(
            audit_runner.subprocess, "Popen",
            return_value=_make_processes([
                (_connection_error_stream(), ""),
            ])[0],
        ):
            result = audit_runner._call_pi(
                "prompt", model="plan", context="phase2_deep", max_retries=1,
            )
        assert result.get("_provider_error") is True
        evidence = result.get("evidence", "")
        assert "Pi provider error: Connection error." in evidence
        assert "Provider: plan" in evidence
        assert "Phase: Phase 2 deep analysis" in evidence
        assert "Attempts: 2" in evidence
        assert "Elapsed:" in evidence
        assert "Remediation:" in evidence
        assert "AUDIT_MAX_CONCURRENCY=1" in evidence
        assert "--force" in evidence

    def test_phase2_child_evidence_uses_actionable_helper(self):
        child = {
            "id": "CHILD-1",
            "title": "Child",
            "ac_results": [
                {"index": 0, "text": "AC1", "verdict": "met",
                 "evidence": "phase1"},
            ],
        }
        provider_result = {
            "verdict": "unmet",
            "evidence": "",
            "extracted_text": "",
            "_provider_error": True,
            "_provider_error_message": "Connection error.",
            "_provider_error_attempts": 2,
            "elapsed_seconds": 3.25,
        }
        with mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log", return_value=provider_result
        ):
            _ci, updated, timeout = audit_runner._deep_analyze_child(
                0, child, "plan", "pi", None, None, mock.MagicMock(),
            )
        assert timeout is True
        evidence = updated["ac_results"][0]["evidence"]
        assert "Pi provider error: Connection error." in evidence
        assert "Provider: plan" in evidence
        assert "Phase: Phase 2 child deep analysis" in evidence
        assert "Attempts: 2" in evidence
        assert "Elapsed: 3.2s" in evidence
        assert "AUDIT_MAX_CONCURRENCY=1" in evidence


class TestSummaryPerAttemptIdentity:
    """AC3: the reliability summary carries a per-attempt identity."""

    def setup_method(self):
        audit_runner._rel_reset()

    def test_summary_carries_run_id_and_started_at(self):
        line = audit_runner.render_reliability_summary(elapsed_seconds=1.0)
        assert "run_id=" in line
        assert "started_at=" in line

    def test_run_id_changes_between_runs(self):
        first_id = _summary_key(
            audit_runner.render_reliability_summary(elapsed_seconds=1.0),
            "run_id",
        )
        audit_runner._rel_reset()
        second_id = _summary_key(
            audit_runner.render_reliability_summary(elapsed_seconds=1.0),
            "run_id",
        )
        assert first_id and second_id
        assert first_id != second_id

    def test_summary_keeps_stable_keys_before_identity(self):
        line = audit_runner.render_reliability_summary(elapsed_seconds=0.5)
        keys = [p.split("=")[0] for p in line.split(" ", 1)[1].split()]
        assert keys == list(audit_runner.RELIABILITY_SUMMARY_KEYS) + [
            "elapsed_seconds", "run_id", "started_at",
        ]


# ---------------------------------------------------------------------------
# Size-aware provider-error diagnosis (SA-0MWXYCDQI0089EOA, C2)
#
# Red-first pin of the diagnosis contract landed by C4
# (SA-0MWXYCG1R003ZWVT). ``_provider_error_evidence`` gains the measured
# prompt-size inputs (``prompt_bytes`` / ``prompt_tokens_est``, the keys C3
# attaches to every ``_call_pi`` result) and classifies the failure so the
# evidence names the cause and selects a cause-specific remediation:
#
# * the measured size (bytes and estimated tokens) is always reported;
# * a prompt whose ``prompt_tokens_est`` exceeds the documented
#   ``_PROMPT_SIZE_OVERFLOW_TOKENS_EST`` threshold is classified
#   ``context_overflow`` and never falls back to the capacity-only
#   remediation;
# * an ordinary-size prompt keeps the existing ``capacity`` / slot guidance
#   so ``SA-0MW0LROWQ000JVTM`` does not regress;
# * the stable ``Pi provider error: <message>`` prefix plus the provider,
#   phase, attempts and elapsed fields are preserved on both paths.
#
# The C1 fixture (``large_parent_phase2``) supplies the incident-sized
# prompt; passing its ``recorded_prompt_size`` explicitly keeps these tests
# independent of C3's measurement implementation (the diagnosis is the unit
# under test here).
# ---------------------------------------------------------------------------

C4_WORK_ITEM = "SA-0MWXYCG1R003ZWVT"

#: Ordinary-size prompt (well under any documented overflow threshold).
_ORDINARY_PROMPT_BYTES = 2_000
_ORDINARY_PROMPT_TOKENS_EST = 500

#: The incident's observed provider signal and retry provenance.
_INCIDENT_MESSAGE = "finish_reason: error"
_INCIDENT_ATTEMPTS = 2
_INCIDENT_ELAPSED_SECONDS = 91.0

#: The capacity-only remediation clause that an oversized prompt must never
#: fall back to (C4 AC3).
_CAPACITY_ONLY_CLAUSE = "set AUDIT_MAX_CONCURRENCY=1 to serialize concurrent audits"


@pytest.fixture(scope="module")
def large_parent_fixture() -> dict:
    """The C1 large-parent fixture, with its measured oversized-prompt size."""
    return build_large_parent_phase2_fixture()


def _sized_evidence(provider_error: str, context: str, model: str, *,
                    prompt_bytes: int, prompt_tokens_est: int,
                    attempts: int | None = None,
                    elapsed_seconds: float | None = None) -> str:
    """Call ``_provider_error_evidence`` with the C4 measured-size contract."""
    return audit_runner._provider_error_evidence(
        provider_error, context, model,
        attempts=attempts,
        elapsed_seconds=elapsed_seconds,
        prompt_bytes=prompt_bytes,
        prompt_tokens_est=prompt_tokens_est,
    )


class TestSizeAwareProviderErrorDiagnosis:
    """AC1: an oversized prompt names its measured size and selects a
    size/context-overflow remediation instead of a capacity-only one."""

    def test_oversized_prompt_reports_measured_size_and_context_cause(
        self, large_parent_fixture,
    ):
        recorded = large_parent_fixture["recorded_prompt_size"]
        evidence = _sized_evidence(
            _INCIDENT_MESSAGE, "phase2_deep", "plan",
            prompt_bytes=recorded["prompt_bytes"],
            prompt_tokens_est=recorded["prompt_tokens_est"],
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        # The measured size is surfaced in both units.
        assert str(recorded["prompt_bytes"]) in evidence
        assert str(recorded["prompt_tokens_est"]) in evidence
        # The diagnosed cause is context overflow, not provider capacity.
        assert "context_overflow" in evidence
        # The oversized path never falls back to the capacity-only clause.
        assert _CAPACITY_ONLY_CLAUSE not in evidence

    def test_oversized_and_ordinary_remediation_differ_by_cause(
        self, large_parent_fixture,
    ):
        recorded = large_parent_fixture["recorded_prompt_size"]
        oversized = _sized_evidence(
            _INCIDENT_MESSAGE, "phase2_deep", "plan",
            prompt_bytes=recorded["prompt_bytes"],
            prompt_tokens_est=recorded["prompt_tokens_est"],
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        ordinary = _sized_evidence(
            _INCIDENT_MESSAGE, "phase2_deep", "plan",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        # Cause-specific remediation: same signal, different size, different
        # diagnosis. The oversized path drops the capacity-only clause while
        # the ordinary path keeps it.
        assert "context_overflow" in oversized
        assert _CAPACITY_ONLY_CLAUSE not in oversized
        assert "context_overflow" not in ordinary
        assert _CAPACITY_ONLY_CLAUSE in ordinary


class TestOrdinaryPromptKeepsCapacityRemediation:
    """AC2: an ordinary-size prompt preserves the capacity/transient
    remediation so SA-0MW0LROWQ000JVTM behaviour does not regress."""

    def test_ordinary_prompt_keeps_capacity_guidance(self):
        evidence = _sized_evidence(
            "Connection error.", "phase2_deep", "plan",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=2,
            elapsed_seconds=3.25,
        )
        # The measured size is still reported for a small prompt.
        assert str(_ORDINARY_PROMPT_BYTES) in evidence
        assert str(_ORDINARY_PROMPT_TOKENS_EST) in evidence
        # The existing slot/concurrency remediation is preserved verbatim.
        assert _CAPACITY_ONLY_CLAUSE in evidence
        assert "--force" in evidence
        # An ordinary prompt is never misdiagnosed as context overflow.
        assert "context_overflow" not in evidence

    def test_unsized_evidence_keeps_capacity_guidance(self):
        """The legacy no-size path keeps the capacity remediation unchanged."""
        evidence = audit_runner._provider_error_evidence(
            "Connection error.", "phase2_deep", "plan",
            attempts=2,
            elapsed_seconds=3.25,
        )
        assert _CAPACITY_ONLY_CLAUSE in evidence
        assert "--force" in evidence
        assert "context_overflow" not in evidence


class TestEvidenceFieldsPreserved:
    """AC3: the stable prefix plus provider, phase, attempts and elapsed
    seconds survive on both the unsized and the sized paths."""

    def test_unsized_evidence_keeps_stable_prefix_and_fields(self):
        evidence = audit_runner._provider_error_evidence(
            "Connection error.", "phase2_deep", "plan",
            attempts=2,
            elapsed_seconds=3.25,
        )
        assert evidence.startswith("Pi provider error: Connection error.")
        assert "Provider: plan" in evidence
        assert "Phase: Phase 2 deep analysis" in evidence
        assert "Attempts: 2" in evidence
        assert "Elapsed: 3.2s" in evidence

    def test_sized_evidence_keeps_stable_prefix_and_fields(
        self, large_parent_fixture,
    ):
        recorded = large_parent_fixture["recorded_prompt_size"]
        evidence = _sized_evidence(
            _INCIDENT_MESSAGE, "phase2_deep", "plan",
            prompt_bytes=recorded["prompt_bytes"],
            prompt_tokens_est=recorded["prompt_tokens_est"],
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert evidence.startswith("Pi provider error: finish_reason: error.")
        assert "Provider: plan" in evidence
        assert "Phase: Phase 2 deep analysis" in evidence
        assert "Attempts: 2" in evidence
        assert "Elapsed: 91.0s" in evidence


class TestOversizedPromptKeepsAcceptanceCriteria:
    """AC4: an oversized prompt never silences or truncates the acceptance
    criteria sent to the model; the full AC list reaches the prompt."""

    def test_full_ac_list_survives_the_oversized_prompt(
        self, large_parent_fixture,
    ):
        prompt = capture_parent_phase2_prompt(large_parent_fixture)

        # The production prompt is materially oversized (the C4 overflow
        # threshold is documented against this measured value) ...
        recorded = large_parent_fixture["recorded_prompt_size"]
        assert recorded["prompt_tokens_est"] >= 3_000
        # ... yet no acceptance criterion is silenced or truncated. Production
        # prompt assembly JSON-encodes the AC list, so compare the escaped form
        # (mirrors test_audit_runner_phase2_prompt_size.py).
        for ac in AC_TEXTS:
            assert json.dumps(ac)[1:-1] in prompt, (
                f"AC truncated from the oversized prompt: {ac[:60]!r}"
            )


class TestIncidentDiagnosisNamesSignalSizeAndCause:
    """AC6: the diagnosis names the observed signal (finish_reason: error,
    ~90 s, 2 attempts), reports the prompt's measured size and identifies the
    likely cause among context overflow, provider capacity or prompt-shape."""

    def test_incident_diagnosis_names_signal_size_and_cause(
        self, large_parent_fixture,
    ):
        recorded = large_parent_fixture["recorded_prompt_size"]
        evidence = _sized_evidence(
            _INCIDENT_MESSAGE, "phase2_deep", "plan",
            prompt_bytes=recorded["prompt_bytes"],
            prompt_tokens_est=recorded["prompt_tokens_est"],
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        # The observed signal and its retry provenance are named.
        assert "finish_reason: error" in evidence
        assert "Attempts: 2" in evidence
        assert "Elapsed: 91.0s" in evidence
        # The measured prompt size is reported.
        assert str(recorded["prompt_bytes"]) in evidence
        assert str(recorded["prompt_tokens_est"]) in evidence
        # A likely cause among the documented categories is identified.
        assert "context_overflow" in evidence


# ---------------------------------------------------------------------------
# Cause classification and call-site propagation
# (SA-0MWXYCG1R003ZWVT, C4)
#
# The classifier maps ``(measured size, attempts, elapsed, message)`` to one
# of ``context_overflow`` / ``capacity`` / ``prompt_shape``, and the measured
# size must reach the insight-bearing evidence from every Phase 2 call site.
# ---------------------------------------------------------------------------

_INCIDENT_PROMPT_BYTES = 19_478
_INCIDENT_PROMPT_TOKENS_EST = 4_870


class TestPromptSizeOverflowThreshold:
    """The documented overflow threshold sits between the measured ordinary
    prompt and the measured incident prompt (AC4)."""

    def test_threshold_is_between_measured_sizes(self, large_parent_fixture):
        threshold = audit_runner._PROMPT_SIZE_OVERFLOW_TOKENS_EST
        recorded = large_parent_fixture["recorded_prompt_size"]
        assert isinstance(threshold, int)
        assert _ORDINARY_PROMPT_TOKENS_EST < threshold
        assert recorded["prompt_tokens_est"] >= threshold

    def test_threshold_is_the_classification_boundary(self):
        """One estimated token below the documented threshold is not an
        overflow; the threshold itself is (it is the diagnostic boundary)."""
        threshold = audit_runner._PROMPT_SIZE_OVERFLOW_TOKENS_EST

        def _cause(tokens: int) -> str:
            return audit_runner._classify_provider_error_cause(
                _INCIDENT_MESSAGE,
                prompt_bytes=tokens * 4,
                prompt_tokens_est=tokens,
                attempts=_INCIDENT_ATTEMPTS,
                elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
            )

        assert _cause(threshold - 1) == "capacity"
        assert _cause(threshold) == "context_overflow"


class TestProviderErrorCauseClassifier:
    """AC1/AC2: the cause classifier distinguishes size, capacity and
    prompt-shape causes from the same provider-error signal."""

    def test_oversized_prompt_is_context_overflow(self):
        cause = audit_runner._classify_provider_error_cause(
            _INCIDENT_MESSAGE,
            prompt_bytes=_INCIDENT_PROMPT_BYTES,
            prompt_tokens_est=_INCIDENT_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert cause == "context_overflow"

    def test_context_marker_is_context_overflow_at_ordinary_size(self):
        cause = audit_runner._classify_provider_error_cause(
            "400 maximum context length exceeded",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert cause == "context_overflow"

    def test_transient_message_at_ordinary_size_is_capacity(self):
        cause = audit_runner._classify_provider_error_cause(
            "Connection error.",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert cause == "capacity"

    def test_unsized_transient_message_is_capacity(self):
        cause = audit_runner._classify_provider_error_cause(
            "Connection error.",
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert cause == "capacity"

    def test_prompt_shape_marker_is_prompt_shape(self):
        cause = audit_runner._classify_provider_error_cause(
            "unexpected end of JSON input",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert cause == "prompt_shape"

    def test_fast_failure_at_ordinary_size_is_prompt_shape(self):
        """A request rejected in well under a second cannot be capacity
        contention — it points at the request shape."""
        cause = audit_runner._classify_provider_error_cause(
            "finish_reason: error",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=0.4,
        )
        assert cause == "prompt_shape"


class TestCauseSpecificRemediation:
    """AC1/AC2/AC3: remediation text follows the classified cause."""

    def test_context_overflow_remediation_is_size_aware(self):
        evidence = _sized_evidence(
            _INCIDENT_MESSAGE, "phase2_deep", "plan",
            prompt_bytes=_INCIDENT_PROMPT_BYTES,
            prompt_tokens_est=_INCIDENT_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert "Cause: context_overflow" in evidence
        assert "reduce the request size" in evidence
        assert _CAPACITY_ONLY_CLAUSE not in evidence

    def test_prompt_shape_remediation_differs_from_capacity(self):
        shape = _sized_evidence(
            "unexpected end of JSON input", "phase2_deep", "plan",
            prompt_bytes=_ORDINARY_PROMPT_BYTES,
            prompt_tokens_est=_ORDINARY_PROMPT_TOKENS_EST,
            attempts=_INCIDENT_ATTEMPTS,
            elapsed_seconds=_INCIDENT_ELAPSED_SECONDS,
        )
        assert "Cause: prompt_shape" in shape
        assert "request shape" in shape
        assert _CAPACITY_ONLY_CLAUSE not in shape


class TestMeasuredSizeReachesPhase2Diagnosis:
    """AC4/AC6: the measured size from the call result reaches the evidence
    of the parent and child Phase 2 provider-error paths."""

    @staticmethod
    def _provider_error_result() -> dict:
        return {
            "verdict": "unmet",
            "evidence": "Pi provider error: finish_reason: error",
            "extracted_text": "",
            "_provider_error": True,
            "_provider_error_message": _INCIDENT_MESSAGE,
            "_provider_error_attempts": _INCIDENT_ATTEMPTS,
            "elapsed_seconds": _INCIDENT_ELAPSED_SECONDS,
            "prompt_bytes": _INCIDENT_PROMPT_BYTES,
            "prompt_tokens_est": _INCIDENT_PROMPT_TOKENS_EST,
        }

    def _assert_size_aware(self, evidence: str) -> None:
        assert str(_INCIDENT_PROMPT_BYTES) in evidence
        assert str(_INCIDENT_PROMPT_TOKENS_EST) in evidence
        assert "context_overflow" in evidence
        assert _CAPACITY_ONLY_CLAUSE not in evidence

    def test_parent_phase2_evidence_carries_measured_size(self):
        issue = {"id": "TEST-1", "title": "Large parent"}
        acs = [{"index": 0, "text": "AC1", "verdict": "met", "evidence": ""}]
        with mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log",
            return_value=self._provider_error_result(),
        ):
            updated_acs, _children, completed = (
                audit_runner._run_phase2_deep_analysis(
                    issue, acs, [], "test-model",
                )
            )
        assert completed is False
        self._assert_size_aware(updated_acs[0]["evidence"])

    def test_child_phase2_evidence_carries_measured_size(self):
        child = {
            "id": "CHILD-1",
            "title": "Child",
            "ac_results": [
                {"index": 0, "text": "AC1", "verdict": "met",
                 "evidence": "phase1"},
            ],
        }
        with mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log",
            return_value=self._provider_error_result(),
        ):
            _ci, updated_child, timed_out = audit_runner._deep_analyze_child(
                0, child, "test-model", "pi", None, None, mock.MagicMock(),
            )
        assert timed_out is True
        self._assert_size_aware(updated_child["ac_results"][0]["evidence"])

    def test_batch_phase2_provider_error_reports_measured_size(
        self, capsys,
    ):
        """The batch path falls back to per-call analysis, but the failure it
        observed is still reported with its measured size and cause."""
        issue = {"id": "TEST-1", "title": "Large parent"}
        acs = [{"index": 0, "text": "AC1", "verdict": "met", "evidence": ""}]
        child = {
            "id": "CHILD-1",
            "title": "Child",
            "ac_results": [
                {"index": 0, "text": "AC1", "verdict": "met",
                 "evidence": "phase1"},
            ],
        }
        batch_error = self._provider_error_result()

        def _call(issue_id, context, prompt, **kwargs):
            return dict(batch_error)

        with mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log", side_effect=_call,
        ):
            _acs, _children, completed = (
                audit_runner._run_phase2_deep_analysis(
                    issue, acs, [child], "test-model", batch_phase2=True,
                )
            )
        assert completed is False
        err = capsys.readouterr().err
        assert "Phase 2 batched deep analysis provider error" in err
        assert str(_INCIDENT_PROMPT_BYTES) in err
        assert str(_INCIDENT_PROMPT_TOKENS_EST) in err
        assert "context_overflow" in err
