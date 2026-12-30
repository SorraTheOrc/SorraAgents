"""Post-push verification refusal routing.

Regression coverage for SA-0MWOTZ17K005RH8P, SA-0MX2HBO4E009UWGO and
SA-0MY9C05O1005X92B. ``_route_post_push_failure_to_triage`` routes on the
verification's **entries**:

* a ``red`` entry is a genuine regression → ``category="test_failure"`` filed
  through the triage helper as a critical blocking ``[test-failure]`` item
  naming the failing test from suite output;
* no ``red`` entry (a cache-miss refusal) files **no** worklog item: it
  records a JSONL ledger line plus a comment on the reporting item
  (SA-0MY9C05O1005X92B).

The refusal itself stays fail-closed in both cases.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from skill.implement.scripts import implement


class _FakeProc:
    returncode = 0
    stdout = '{"created": false, "matchedId": "SA-EXISTING"}'
    stderr = ""


def _capture_triage_payload(monkeypatch) -> dict:
    """Patch the triage subprocess call and return the captured JSON payload."""
    captured: dict = {}

    def fake_run(cmd, **_kwargs):
        # cmd == [python, <helper path>, json.dumps(payload)]
        captured["payload"] = json.loads(cmd[-1])
        captured["cmd"] = list(cmd)
        return _FakeProc()

    monkeypatch.setattr(implement.subprocess, "run", fake_run)
    return captured


def _forbid_helper(monkeypatch) -> None:
    """Fail the test if the triage helper subprocess is invoked."""

    def fake_run(cmd, **_kwargs):
        raise AssertionError(f"triage helper must not be invoked: {cmd!r}")

    monkeypatch.setattr(implement.subprocess, "run", fake_run)


def _capture_gate_artefact_recording(monkeypatch, tmp_path: Path) -> dict:
    """Patch the ledger path and comment helper, returning capture buckets."""
    captured: dict = {"comments": [], "ledger": tmp_path / "logs" / "gate-artefacts.jsonl"}

    def fake_comment(work_item_id, comment):
        captured["comments"].append((work_item_id, comment))
        return True

    monkeypatch.setattr(implement, "wl_add_comment", fake_comment)
    monkeypatch.setattr(
        implement, "_gate_artefact_ledger_path", lambda _wid: captured["ledger"]
    )
    _forbid_helper(monkeypatch)
    return captured


def _missing_verification() -> dict:
    return {
        "verdict": implement.POST_PUSH_VERDICT_MISSING,
        "tree": "tree-abc123",
        "entries": [
            {
                "command": "pytest -q -r a --disable-warnings",
                "verdict": implement.POST_PUSH_VERDICT_MISSING,
                "cache_root": None,
            }
        ],
        "reason": "",
    }


def _red_verification() -> dict:
    return {
        "verdict": implement.POST_PUSH_VERDICT_RED,
        "entries": [
            {
                "command": "pytest -q -r a --disable-warnings",
                "verdict": implement.POST_PUSH_VERDICT_RED,
                "exit_code": 1,
                "stdout": "FAILED tests/test_demo.py::test_boom - AssertionError\n",
                "stderr": "Traceback (most recent call last):\n  ...\n",
            }
        ],
        "reason": "",
    }


# ---------------------------------------------------------------------------
# _post_push_failure_test_name
# ---------------------------------------------------------------------------


def test_red_verification_names_the_failing_test_from_output():
    """AC2: a red entry still names the failing test from its suite output."""
    assert (
        implement._post_push_failure_test_name(_red_verification())
        == "tests/test_demo.py::test_boom"
    )


def test_missing_verification_is_named_by_the_gate_signature():
    """A cache miss has no failing test, so it is named by the gate itself."""
    assert implement._post_push_failure_test_name(_missing_verification()) == (
        "post-push full-suite verification: no valid full-suite cache entry"
    )


# ---------------------------------------------------------------------------
# Cache-miss routing: ledger + reporting-item comment, no worklog item
# ---------------------------------------------------------------------------


def test_missing_verdict_files_no_item_and_records_comment_and_ledger(
    monkeypatch, tmp_path
):
    """AC1: a cache miss records a ledger line + comment, never calls the helper."""
    captured = _capture_gate_artefact_recording(monkeypatch, tmp_path)

    result = implement._route_post_push_failure_to_triage(
        _missing_verification(), "abc1234", "SA-WIP"
    )

    assert result["success"] is True
    assert result["category"] == "gate_artefact"
    assert result["comment_added"] is True
    assert result["ledger_written"] is True

    # A comment is recorded on the reporting work item naming the evidence and
    # the agent-satisfiable remediation.
    assert len(captured["comments"]) == 1
    wid, comment = captured["comments"][0]
    assert wid == "SA-WIP"
    assert "abc1234" in comment
    assert "tree-abc123" in comment
    assert "pytest -q -r a --disable-warnings" in comment
    assert "run_tests.py --scope full" in comment
    assert "implement.py finish SA-WIP" in comment

    # The ledger holds exactly one JSON line with the documented fields.
    lines = captured["ledger"].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["commit"] == "abc1234"
    assert record["tree"] == "tree-abc123"
    assert record["reporting_item_id"] == "SA-WIP"
    assert record["missing_commands"] == ["pytest -q -r a --disable-warnings"]
    assert record["timestamp"]
    assert record["repo"]


def test_observed_cache_gap_payload_is_recorded_not_filed(monkeypatch, tmp_path):
    """AC1: the observed Phonon payload records without filing an item."""
    captured = _capture_gate_artefact_recording(monkeypatch, tmp_path)
    verification = {
        "verdict": implement.POST_PUSH_VERDICT_MISSING,
        "tree": "tree-034b245",
        "entries": [
            {
                "command": "npm --silent test",
                "verdict": implement.POST_PUSH_VERDICT_MISSING,
                "cache_root": None,
            }
        ],
        "reason": "",
    }

    implement._route_post_push_failure_to_triage(verification, "034b245", "SA-WIP")

    assert len(captured["comments"]) == 1
    assert "npm --silent test" in captured["comments"][0][1]
    record = json.loads(captured["ledger"].read_text(encoding="utf-8").strip())
    assert record["missing_commands"] == ["npm --silent test"]
    assert record["commit"] == "034b245"


def test_mixed_aggregate_without_red_is_recorded_as_cache_miss(
    monkeypatch, tmp_path
):
    """AC1: a green+missing verification (no red entry) records; no item filed."""
    captured = _capture_gate_artefact_recording(monkeypatch, tmp_path)
    verification = {
        "verdict": implement.POST_PUSH_VERDICT_MISSING,
        "tree": "tree-mixed",
        "entries": [
            {
                "command": "pytest -q -r a --disable-warnings",
                "verdict": implement.POST_PUSH_VERDICT_GREEN,
                "exit_code": 0,
            },
            {
                "command": "npm --silent test",
                "verdict": implement.POST_PUSH_VERDICT_MISSING,
                "cache_root": None,
            },
        ],
        "reason": "",
    }

    implement._route_post_push_failure_to_triage(verification, "abc1234", "SA-WIP")

    record = json.loads(captured["ledger"].read_text(encoding="utf-8").strip())
    assert record["missing_commands"] == ["npm --silent test"]


def test_missing_verdict_without_reporting_item_skips_comment(
    monkeypatch, tmp_path
):
    """AC1: with no reporting item the ledger line is still written."""
    captured = _capture_gate_artefact_recording(monkeypatch, tmp_path)

    result = implement._route_post_push_failure_to_triage(
        _missing_verification(), "abc1234", ""
    )

    assert result["comment_added"] is False
    assert captured["comments"] == []
    assert captured["ledger"].exists()


# ---------------------------------------------------------------------------
# Red routing unchanged: critical test-failure item through the helper
# ---------------------------------------------------------------------------


def test_red_verdict_is_routed_as_a_test_failure(monkeypatch):
    """AC2: a ``verdict=red`` refusal keeps the critical test-failure routing."""
    captured = _capture_triage_payload(monkeypatch)

    implement._route_post_push_failure_to_triage(
        _red_verification(), "abc1234", "SA-WIP"
    )

    payload = captured["payload"]
    assert payload["category"] == "test_failure"
    assert payload["test_name"] == "tests/test_demo.py::test_boom"
    assert payload["commit_hash"] == "abc1234"
    # The red failure still blocks the reporting work item.
    assert payload["parent_work_item_id"] == "SA-WIP"


def test_mixed_verification_signature_is_the_red_entry(monkeypatch):
    """AC2: a red+missing verification is a test-failure whose signature is red."""
    captured = _capture_triage_payload(monkeypatch)
    verification = {
        # Aggregate: red wins over missing — the case the old aggregate-keyed
        # routing mis-signatured as the cache gap.
        "verdict": implement.POST_PUSH_VERDICT_RED,
        "entries": [
            {
                "command": "npm --silent test",
                "verdict": implement.POST_PUSH_VERDICT_MISSING,
                "cache_root": None,
            },
            {
                "command": "pytest -q -r a --disable-warnings",
                "verdict": implement.POST_PUSH_VERDICT_RED,
                "exit_code": 1,
                "stdout": "FAILED tests/test_demo.py::test_boom - AssertionError\n",
                "stderr": "",
            },
        ],
        "reason": "",
    }

    implement._route_post_push_failure_to_triage(verification, "abc1234", "SA-WIP")

    payload = captured["payload"]
    assert payload["category"] == "test_failure"
    # AC2: the signature names the actionable red entry, never the cache gap.
    assert payload["test_name"] == "tests/test_demo.py::test_boom"
    assert "cache entry" not in payload["test_name"]
    # AC2: the genuine regression still blocks the implementing item.
    assert payload["parent_work_item_id"] == "SA-WIP"
    # AC2: the cache gap survives as supporting evidence only.
    assert payload["supporting_evidence"] == [
        "No valid full-suite cache entry for: npm --silent test"
    ]


def test_routing_still_forwards_the_helper_result(monkeypatch):
    """The helper's structured report is passed back to the caller."""
    _capture_triage_payload(monkeypatch)

    result = implement._route_post_push_failure_to_triage(
        _red_verification(), "abc1234", "SA-WIP"
    )

    assert result["success"] is True
    assert result["report"]["matchedId"] == "SA-EXISTING"
