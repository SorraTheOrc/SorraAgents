"""Schema-aware content fingerprint with an accepted schema set
(SA-0MX1UQPBY003Z35M, parent SA-0MX1TWA02003XA6F).

The audit runner's ``_AUDIT_CONTENT_FINGERPRINT_SCHEMA`` was a single exact
value; landing the schema-3 payload (title + description + the ordered
acceptance-criteria rows) turns it into an accepted set ``{2, 3}``, so a
stored audit declaring either schema is validated with that schema's formula
and an out-of-set declaration is rejected. This module pins that contract:

* the accepted set, the newest-default schema and the JSON-serialisable
  probe form (``sorted(...)``);
* the schema-3 digest over title + description + AC rows, matching the
  recorded parity fixture byte for byte, with the prose-fallback and
  no-rows cases deterministic;
* the legacy schema-2 digest reproduced byte for byte and a stored
  ``(v2)`` marker line staying fresh through the gate;
* freshness re-derivation under the STORED schema (no mismatched-formula
  comparisons) and out-of-set rejection;
* ``check-freshness`` keeping its documented output keys for both schemas;
* the acceptance-criteria table staying read-only on the fingerprint path.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.wl_helpers import (
    load_schema3_fixture,
    make_ac_show_runner,
)

FIXTURE = load_schema3_fixture()

_WORKLOG_DIR = "/tmp/wl-fingerprint-schema3-nonexistent"

_ITEM = {
    "id": "TEST-1",
    "title": "Schema-aware digest",
    "description": "## Acceptance Criteria\n- AC1: the digest is criterion-aware",
}
_ROWS = [
    {"id": "SA-A1", "position": 0, "text": "AC1: the digest is criterion-aware",
     "status": "unmet"},
]


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic tests."""
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot",
        return_value=contextlib.nullcontext(),
    ):
        yield


def _report(prefix: str, digest: str, verdict: str = "Yes") -> str:
    """A stored audit report body carrying one fingerprint marker line."""
    return (
        f"Ready to close: {verdict}\n\n"
        f"Audit report for work item TEST-1\n\n"
        f"{prefix}{digest}\n\n## Summary\nok"
    )


def _rows_runner(rows, work_item):
    """Mock wl runner serving an AC table plus a plain ``wl show``."""
    def _runner(cmd):
        tokens = [str(token) for token in cmd]
        if "ac" in tokens:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItemId": work_item.get("id", "TEST-1"),
                    "criteria": rows,
                    "count": len(rows),
                }),
                stderr="",
            )
        if "show" in tokens:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True, "workItem": work_item}),
                stderr="",
            )
        raise AssertionError(f"unexpected wl command: {tokens}")
    return _runner


def _check_freshness_direct(raw_output, work_item, *, runner=None,
                            audited_at="2026-10-29T00:10:00.000Z",
                            updated_at="2026-10-28T00:00:00.000Z"):
    """Run the real freshness gate with a mocked ``_run_wl``."""
    def _fake_run_wl(runner, cmd, worklog_dir=None):
        cmd_str = " ".join(cmd)
        if "audit-show" in cmd_str:
            return {
                "success": True,
                "audit": {"auditedAt": audited_at, "rawOutput": raw_output},
            }
        if "show" in cmd_str and "--children" not in cmd_str:
            return {
                "success": True,
                "workItem": dict(work_item,
                                 updatedAt=updated_at),
            }
        raise AssertionError(f"unexpected wl cmd in gate: {cmd_str}")

    with mock.patch.object(
        audit_runner, "_run_wl", side_effect=_fake_run_wl
    ):
        item_for_gate = dict(work_item, updatedAt=updated_at)
        return audit_runner._check_audit_freshness(
            runner if runner is not None else (lambda cmd: None),
            work_item.get("id", "TEST-1"), work_item=item_for_gate,
        )


# ===========================================================================
# AC1/AC5 — accepted schema set and the JSON-serialisable probe form
# ===========================================================================


class TestAcceptedSchemaSet:
    def test_constants_declare_both_transition_schemas(self):
        assert audit_runner._AUDIT_CONTENT_FINGERPRINT_SCHEMAS == frozenset(
            {2, 3}
        )
        assert audit_runner._AUDIT_CONTENT_FINGERPRINT_SCHEMA == 3
        assert audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES == {
            2: "Audit content fingerprint (v2): ",
            3: "Audit content fingerprint (v3): ",
        }
        # The exported single-attribute prefix tracks the newest schema so
        # emission and the digest formula stay in lockstep.
        assert audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX == (
            audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES[3]
        )

    def test_probe_form_is_json_serialisable(self):
        """The accepted set serialises through ``sorted(...)`` — what the
        ContextHub ``python3 -c`` probe consumes."""
        serialised = sorted(audit_runner._AUDIT_CONTENT_FINGERPRINT_SCHEMAS)
        assert serialised == [2, 3]
        assert isinstance(serialised, list)
        assert json.loads(json.dumps(serialised)) == [2, 3]
        # The per-schema marker dict is JSON-encodable too.
        assert isinstance(audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES, dict)
        assert json.loads(json.dumps(
            audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES
        )) == {"2": "Audit content fingerprint (v2): ",
               "3": "Audit content fingerprint (v3): "}

    def test_prefix_helper_selects_the_declared_schema(self):
        assert audit_runner._content_fingerprint_prefix(2) == (
            "Audit content fingerprint (v2): "
        )
        assert audit_runner._content_fingerprint_prefix(3) == (
            "Audit content fingerprint (v3): "
        )

    @pytest.mark.parametrize("schema", [1, 4, "not-a-schema", None])
    def test_out_of_set_prefix_raises(self, schema):
        with pytest.raises(ValueError):
            audit_runner._content_fingerprint_prefix(schema)


# ===========================================================================
# AC2 — schema-3 digest over title + description + ordered AC rows
# ===========================================================================


class TestSchema3Digest:
    def test_digest_matches_recorded_fixture_bytes(self):
        """The produced schema-3 digest reproduces the recorded parity
        fixture byte for byte (non-ASCII criterion text included)."""
        work_item = {
            "title": FIXTURE["title"],
            "description": FIXTURE["description"],
        }
        digest = audit_runner._compute_content_fingerprint(
            None, "SA-0MX1UQJQ1007PEST", work_item=work_item,
            acceptance_criteria=FIXTURE["acceptance_criteria"],
        )
        assert digest == FIXTURE["expected_sha256"]

    def test_payload_hashes_exactly_the_ordered_row_keys(self):
        """Each hashed row projects onto {id, position, text, status} and the
        payload contains exactly the documented keys."""
        captured: list[str] = []
        real_sha256 = audit_runner.hashlib.sha256

        def _capture(data: bytes, *args, **kwargs):
            captured.append(data.decode("utf-8"))
            return real_sha256(data, *args, **kwargs)

        with mock.patch.object(
            audit_runner.hashlib, "sha256", side_effect=_capture
        ):
            audit_runner._compute_content_fingerprint(
                None, "SA-X", work_item=_ITEM,
                acceptance_criteria=_ROWS,
            )

        payload = json.loads(captured[-1])
        assert set(payload) == {
            "schema", "title_hash", "description_hash", "acceptance_criteria",
        }
        assert payload["schema"] == 3
        assert payload["acceptance_criteria"] == [
            {"id": "SA-A1", "position": 0,
             "text": "AC1: the digest is criterion-aware", "status": "unmet"},
        ]

    def test_fetch_acceptance_criteria_drives_the_digest(self):
        """With no prefetched rows the rows are read through the shared
        reader (`fetch_acceptance_criteria`) on the runner — and a row text
        change there flips the digest."""
        runner = make_ac_show_runner(work_item_id="TEST-1")
        work_item = {"title": "T", "description": "D"}
        baseline = audit_runner._compute_content_fingerprint(
            runner, "TEST-1", work_item=work_item,
        )
        assert baseline is not None

        changed = [{"id": "SA-A0001", "position": 0,
                    "text": "re-worded criterion", "status": "met"}]
        changed_runner = make_ac_show_runner(
            rows=changed, work_item_id="TEST-1",
        )
        flipped = audit_runner._compute_content_fingerprint(
            changed_runner, "TEST-1", work_item=work_item,
        )
        assert flipped is not None
        assert flipped != baseline

    def test_prose_fallback_rows_hash_deterministically(self):
        """A migrated store with an empty table falls back to description
        prose; prose rows hash with id/status None and repeat exactly."""
        description = "## Acceptance Criteria\n- Prose criterion"
        runner = make_ac_show_runner(
            rows=[], work_item_id="TEST-1", description=description,
        )
        work_item = {"title": "T", "description": description}

        captured: list[str] = []
        real_sha256 = audit_runner.hashlib.sha256

        def _capture(data: bytes, *args, **kwargs):
            captured.append(data.decode("utf-8"))
            return real_sha256(data, *args, **kwargs)

        with mock.patch.object(
            audit_runner.hashlib, "sha256", side_effect=_capture
        ):
            fp1 = audit_runner._compute_content_fingerprint(
                runner, "TEST-1", work_item=work_item,
            )
            fp2 = audit_runner._compute_content_fingerprint(
                runner, "TEST-1", work_item=work_item,
            )
        assert fp1 == fp2
        payload = json.loads(captured[-1])
        assert payload["acceptance_criteria"] == [
            {"id": None, "position": 0, "text": "Prose criterion",
             "status": None},
        ]

    def test_no_rows_hashes_the_empty_list(self):
        """An item with no criteria at all (empty table, no prose section)
        hashes ``acceptance_criteria: []`` — deterministic, never an error."""
        runner = make_ac_show_runner(
            rows=[], work_item_id="TEST-1", description="No criteria here",
        )
        fp1 = audit_runner._compute_content_fingerprint(
            runner, "TEST-1", work_item={"title": "T", "description": "no AC"},
        )
        fp2 = audit_runner._compute_content_fingerprint(
            runner, "TEST-1", work_item={"title": "T", "description": "no AC"},
        )
        assert fp1 is not None and fp1 == fp2
        assert len(fp1) == 64

    def test_unknown_ac_subcommand_falls_back_to_prose(self):
        """A pre-``ac`` ``wl`` (unknown subcommand) still yields a digest via
        the prose fallback."""
        description = "## Acceptance Criteria\n- Spoken criterion"
        runner = make_ac_show_runner(
            work_item_id="TEST-1", description=description,
            support_ac=False,
        )
        digest = audit_runner._compute_content_fingerprint(
            runner, "TEST-1",
            work_item={"title": "T", "description": description},
        )
        assert digest is not None and len(digest) == 64

    def test_criterion_text_status_and_order_are_sensitive(self):
        """A criterion text, status or order change flips the digest."""
        work_item = {"title": "T", "description": "D"}
        two_rows = [
            {"id": "A1", "position": 0, "text": "one", "status": "unmet"},
            {"id": "A2", "position": 1, "text": "two", "status": "met"},
        ]
        baseline = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=work_item, acceptance_criteria=two_rows,
        )

        text_changed = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=work_item,
            acceptance_criteria=[{"id": "A1", "position": 0,
                                  "text": "one changed", "status": "unmet"},
                                 two_rows[1]],
        )
        status_changed = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=work_item,
            acceptance_criteria=[{"id": "A1", "position": 0,
                                  "text": "one", "status": "met"},
                                 two_rows[1]],
        )
        order_changed = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=work_item,
            acceptance_criteria=[two_rows[1], two_rows[0]],
        )
        metadata_only = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=work_item,
            acceptance_criteria=[{"id": "A1", "position": 0,
                                  "text": "one", "status": "unmet",
                                  "original_text": "different prior wording",
                                  "justification": "not hashed"},
                                 two_rows[1]],
        )
        assert baseline is not None
        assert text_changed != baseline
        assert status_changed != baseline
        assert order_changed != baseline
        # Modification metadata is not part of the digest.
        assert metadata_only == baseline

    def test_comments_and_lifecycle_fields_never_contribute(self):
        """Comment-derived input and lifecycle fields are not hashed."""
        plain = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=_ITEM, acceptance_criteria=_ROWS,
        )
        decorated = audit_runner._compute_content_fingerprint(
            None, "SA-X",
            work_item={**_ITEM, "status": "completed", "stage": "in_review",
                       "priority": "critical", "assignee": "someone",
                       "sortIndex": 1,
                       "updatedAt": "2030-01-01T00:00:00.000Z",
                       "comments": [{"comment": f"committed as {'a' * 40}"}]},
            acceptance_criteria=_ROWS,
        )
        assert plain == decorated

    def test_out_of_set_schema_fails_open(self):
        assert audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=_ITEM, schema=1,
            acceptance_criteria=_ROWS,
        ) is None
        assert audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=_ITEM, schema=4,
            acceptance_criteria=_ROWS,
        ) is None

    def test_ac_fetch_failure_fails_open(self):
        """A runner that cannot serve the AC table → None (fail open → the
        pipeline re-runs; a criterion-blind digest is never produced)."""
        def _boom(cmd):
            raise OSError("wl unavailable")

        assert audit_runner._compute_content_fingerprint(
            _boom, "SA-X", work_item=_ITEM,
        ) is None

    def test_prefetched_rows_skip_the_runner(self):
        """acceptance_criteria= mirrors work_item=: no AC fetch happens, so a
        broken runner does not fail the computation."""
        def _boom(cmd):
            raise OSError("wl unavailable")

        digest = audit_runner._compute_content_fingerprint(
            _boom, "SA-X", work_item=_ITEM, acceptance_criteria=_ROWS,
        )
        assert digest is not None and len(digest) == 64


# ===========================================================================
# AC3 — legacy schema-2 digest reproduces and validates v2 markers
# ===========================================================================


class TestSchema2LegacyReproduction:
    def test_schema2_payload_is_the_exact_legacy_three_keys(self):
        captured: list[str] = []
        real_sha256 = audit_runner.hashlib.sha256

        def _capture(data: bytes, *args, **kwargs):
            captured.append(data.decode("utf-8"))
            return real_sha256(data, *args, **kwargs)

        with mock.patch.object(
            audit_runner.hashlib, "sha256", side_effect=_capture
        ):
            digest = audit_runner._compute_content_fingerprint(
                None, "SA-X", work_item=_ITEM, schema=2,
            )
        assert digest is not None
        payload = json.loads(captured[-1])
        assert set(payload) == {"schema", "title_hash", "description_hash"}
        assert payload["schema"] == 2
        assert "acceptance_criteria" not in payload

    def test_schema2_digest_equals_hand_built_legacy_payload(self):
        """Byte-for-byte reproduction: schema=2 over the same item equals the
        sha256 of the canonical legacy payload computed independently."""
        payload = json.dumps({
            "schema": 2,
            "title_hash": hashlib.sha256(
                _ITEM["title"].encode("utf-8")).hexdigest(),
            "description_hash": hashlib.sha256(
                _ITEM["description"].encode("utf-8")).hexdigest(),
        }, sort_keys=True)
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        actual = audit_runner._compute_content_fingerprint(
            None, "SA-X", work_item=_ITEM, schema=2,
        )
        assert actual == expected

    def test_stored_v2_marker_line_stays_fresh(self):
        """An unchanged item whose stored report declares schema 2 is FRESH:
        the gate re-derives with the schema-2 formula and reuses the report."""
        fp2 = audit_runner._compute_content_fingerprint(
            None, "TEST-1", work_item=_ITEM, schema=2,
        )
        assert fp2 is not None
        raw = _report("Audit content fingerprint (v2): ", fp2)

        result = _check_freshness_direct(raw, _ITEM)
        assert result == raw


# ===========================================================================
# AC1/AC4 — freshness gate re-derives under the stored schema; out-of-set
# declarations are rejected
# ===========================================================================


class TestFreshnessGateSchemaAware:
    def test_v3_declared_audit_of_unchanged_item_is_fresh(self):
        """A stored ``(v3)`` report is validated with the schema-3 formula
        (criterion-aware) and reused when content is unchanged."""
        digest = audit_runner._compute_content_fingerprint(
            None, "TEST-1", work_item=_ITEM, acceptance_criteria=_ROWS,
        )
        assert digest is not None
        raw = _report("Audit content fingerprint (v3): ", digest)

        result = _check_freshness_direct(
            raw, _ITEM, runner=_rows_runner(_ROWS, _ITEM),
        )
        assert result == raw

    def test_v3_criterion_change_flips_freshness(self):
        """A criterion text change invalidates a stored ``(v3)`` audit even
        when title/description are untouched (AC4 sensitivity through the
        gate)."""
        digest = audit_runner._compute_content_fingerprint(
            None, "TEST-1", work_item=_ITEM, acceptance_criteria=_ROWS,
        )
        raw = _report("Audit content fingerprint (v3): ", digest)

        changed_rows = [_ROWS[0] | {"text": "re-worded criterion"}]
        result = _check_freshness_direct(
            raw, _ITEM, runner=_rows_runner(changed_rows, _ITEM),
        )
        assert result is None

    def test_v2_marker_is_never_misvalidated_by_schema3_formula(self):
        """A schema-2 report of UNCHANGED content stays fresh even though the
        current default computation is schema-3 — the declared schema drives
        the formula (the mismatched-formula hazard is gone)."""
        fp2 = audit_runner._compute_content_fingerprint(
            None, "TEST-1", work_item=_ITEM, schema=2,
        )
        raw = _report("Audit content fingerprint (v2): ", fp2)
        # No AC table needed: schema 2 validates without the runner.
        result = _check_freshness_direct(raw, _ITEM)
        assert result == raw

    def test_out_of_set_declaration_rejected_not_time_fresh(self):
        """A ``(v4)`` declaration is never accepted — even when the timestamps
        would make the time-floor gate fresh, the gate must re-run the
        pipeline instead of trusting an unknown formula."""
        raw = _report("Audit content fingerprint (v4): ", "a" * 64)
        # auditedAt NOW (very fresh) with an OLD updatedAt: the legacy
        # time floor WOULD say fresh — the rejection must win.
        result = _check_freshness_direct(
            raw, _ITEM,
            audited_at="2026-10-29T00:10:00.000Z",
            updated_at="2026-01-01T00:00:00.000Z",
        )
        assert result is None

    def test_unversioned_legacy_line_still_ignored(self):
        """Unversioned legacy lines stay ignored (time floor applies)."""
        raw = _report("Audit content fingerprint: ", "a" * 64)
        # Extraction returns None → the report is not content-gated.
        assert audit_runner._extract_content_fingerprint(raw) is None
        result = _check_freshness_direct(
            raw, _ITEM,
            audited_at="2026-10-29T00:10:00.000Z",
            updated_at="2026-10-28T00:00:00.000Z",
        )
        assert result == raw


# ===========================================================================
# AC1 — extraction returns (schema, digest) for both schemas
# ===========================================================================


class TestExtractionReturnsSchema:
    def test_v2_extraction(self):
        line = "Audit content fingerprint (v2): " + "b" * 64
        assert audit_runner._extract_content_fingerprint(
            "Ready to close: Yes\n\n" + line
        ) == (2, "b" * 64)

    def test_v3_extraction(self):
        line = "Audit content fingerprint (v3): " + "c" * 64
        assert audit_runner._extract_content_fingerprint(
            "Ready to close: Yes\n\n" + line
        ) == (3, "c" * 64)

    def test_out_of_set_extraction_returns_schema(self):
        """An out-of-set declaration is still EXTRACTED with its schema so
        the caller can reject it explicitly (never silently ignored)."""
        assert audit_runner._extract_content_fingerprint(
            "Audit content fingerprint (v4): deadbeef"
        ) == (4, "deadbeef")

    def test_no_fingerprint_returns_none(self):
        assert audit_runner._extract_content_fingerprint(
            "Ready to close: Yes\n\n## Summary\nok"
        ) is None


# ===========================================================================
# AC6 — check-freshness probe keeps its keys and works for both schemas
# ===========================================================================


class TestCmdCheckFreshnessBothSchemas:
    def _completed(self, stdout: str):
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def _audit_show(self, raw_output: str | None):
        audit = None if raw_output is None else {
            "auditedAt": "2026-09-04T10:00:00Z", "rawOutput": raw_output,
        }
        return self._completed(json.dumps({
            "success": True, "workItemId": "SA-1", "audit": audit,
        }))

    def _run_probe(self, raw_output, gate_result):
        runner = lambda cmd: self._audit_show(raw_output)
        with mock.patch.object(audit_runner, "_default_runner", runner), \
             mock.patch.object(
                 audit_runner, "_check_audit_freshness",
                 return_value=gate_result,
             ):
            audit_runner.cmd_check_freshness("SA-1", worklog_dir=_WORKLOG_DIR)

    def test_v2_stored_audit_schema_2_fresh(self, capsys):
        raw = _report("Audit content fingerprint (v2): ", "a" * 64)
        self._run_probe(raw, raw)
        out = json.loads(capsys.readouterr().out)
        assert set(out) == {
            "workItemId", "fresh", "hasFingerprint", "auditedAt", "reason",
        }
        assert out["fresh"] is True
        assert out["hasFingerprint"] is True
        assert out["reason"] == "content fingerprint unchanged"

    def test_v3_stored_audit_schema_3_fresh(self, capsys):
        raw = _report("Audit content fingerprint (v3): ", "a" * 64)
        self._run_probe(raw, raw)
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is True
        assert out["hasFingerprint"] is True
        assert out["reason"] == "content fingerprint unchanged"

    def test_v3_stored_audit_stale_when_content_changed(self, capsys):
        raw = _report("Audit content fingerprint (v3): ", "a" * 64)
        self._run_probe(raw, None)
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is False
        assert out["hasFingerprint"] is True
        assert out["reason"] == "content changed"

    def test_out_of_set_declaration_reports_unsupported(self, capsys):
        raw = _report("Audit content fingerprint (v9): ", "a" * 64)
        self._run_probe(raw, None)
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is False
        assert out["hasFingerprint"] is False
        assert out["reason"] == "declared fingerprint schema unsupported"

    def test_unversioned_legacy_line_keeps_legacy_reason(self, capsys):
        raw = "Ready to close: Yes\n\nAudit content fingerprint: a" * 64
        self._run_probe(raw, None)
        out = json.loads(capsys.readouterr().out)
        assert out["hasFingerprint"] is False
        assert out["reason"] == "stale (legacy audit, time gate)"


# ===========================================================================
# AC7 — the acceptance-criteria table path is read-only
# ===========================================================================


class TestAcTablePathReadOnly:
    def test_digest_computation_never_writes(self):
        """The schema-3 digest issues only read invocations: no write verb
        ever reaches the fake runner, and repeated computation is stable."""
        calls: list[list[str]] = []
        inner = make_ac_show_runner(work_item_id="TEST-1")

        def runner(cmd):
            calls.append([str(token) for token in cmd])
            return inner(cmd)

        work_item = {"title": "T", "description": "D"}
        fp1 = audit_runner._compute_content_fingerprint(
            runner, "TEST-1", work_item=work_item,
        )
        fp2 = audit_runner._compute_content_fingerprint(
            runner, "TEST-1", work_item=work_item,
        )
        assert fp1 is not None and fp1 == fp2

        write_verbs = {
            "add", "create", "update", "delete", "close", "comment",
            "audit-set", "audit-text", "set",
        }
        assert calls, "the AC path must have been exercised"
        for call in calls:
            assert not (write_verbs & set(call)), call
