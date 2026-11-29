"""Executable contract for the schema-3 audit content fingerprint.

Covers SA-0MX1UQJQ1007PEST (parent SA-0MX1TWA02003XA6F): the shared
fixture, the fake-runner helpers and the cross-repo parity discovery that
every later schema-3 child asserts against.

What is pinned here
-------------------
* A schema-3 payload fixture (title, description, ordered acceptance-criteria
  rows including one ``modified`` row and non-ASCII criterion text) records
  the exact canonical JSON and sha256 digest.
* An **independent** canonical-JSON reference implementation (not a call to
  ``json.dumps``) reproduces those recorded bytes, so an ``ensure_ascii`` or
  separator drift in the production serialiser turns this test red.
* ``wl_helpers`` exposes a schema-aware report-marker helper and an
  ``ac show`` fake-runner builder covering table rows, an empty table and the
  unknown-subcommand prose fallback.
* The ContextHub discovery helper reports availability (or unavailability)
  without ever raising when the repository or TypeScript tooling is absent.

The fixture text deliberately mixes ASCII, Latin-1 (``café``/``über``) and a
supplementary-plane symbol (``✅``) so the recorded bytes exercise Python's
``ensure_ascii=True`` escaping — the drift the cross-repo parity test guards.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.tests.wl_helpers import (
    AUDIT_CONTENT_FINGERPRINT_LATEST_SCHEMA,
    AUDIT_CONTENT_FINGERPRINT_PREFIXES,
    SCHEMA3_FIXTURE_PATH,
    ac_show_response,
    audit_content_fingerprint_prefix,
    audit_show_response,
    canonical_json,
    discover_context_hub,
    load_schema3_fixture,
    make_ac_show_runner,
    schema3_payload,
    unknown_ac_subcommand_response,
)
from shared.tree_coverage import fetch_acceptance_criteria

FIXTURE = load_schema3_fixture()


# ===========================================================================
# AC1 — the schema-3 fixture reproduces its recorded bytes independently
# ===========================================================================


class TestSchema3FixtureContract:
    def test_fixture_is_schema_3_with_ordered_modifiable_rows(self):
        assert FIXTURE["schema"] == 3
        rows = FIXTURE["acceptance_criteria"]
        assert [row["position"] for row in rows] == [0, 1, 2]
        assert [row["id"] for row in rows] == ["SA-A0001", "SA-A0002", "SA-A0003"]
        modified = [row for row in rows if row["status"] == "modified"]
        assert len(modified) == 1
        assert modified[0]["original_text"]
        assert modified[0]["original_text"] != modified[0]["text"]

    def test_fixture_carries_non_ascii_criterion_text(self):
        criterion_text = " ".join(
            row["text"] for row in FIXTURE["acceptance_criteria"]
        )
        assert "café" in criterion_text
        assert "über" in criterion_text
        assert "✅" in criterion_text

    def test_payload_projects_rows_onto_the_hashed_keys(self):
        payload = schema3_payload(FIXTURE)
        assert set(payload) == {
            "schema",
            "title_hash",
            "description_hash",
            "acceptance_criteria",
        }
        assert payload["schema"] == 3
        for row in payload["acceptance_criteria"]:
            # Only the current row text/status/identity/order is hashed; the
            # modified row's original_text/justification is metadata.
            assert set(row) == {"id", "position", "text", "status"}

    def test_recorded_canonical_json_is_reproduced_by_the_reference(self):
        canonical = canonical_json(schema3_payload(FIXTURE))
        assert canonical == FIXTURE["expected_canonical_json"]

    def test_recorded_digest_is_reproduced_by_the_reference(self):
        canonical = canonical_json(schema3_payload(FIXTURE))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        assert digest == FIXTURE["expected_sha256"]

    def test_recorded_bytes_equal_the_production_json_dumps(self):
        """The fixture records what the real implementation would serialise.

        The independent reference and Python's ``json.dumps(sort_keys=True)``
        must agree; if they diverge here the fixture itself is the drift.
        """
        payload = schema3_payload(FIXTURE)
        assert json.dumps(payload, sort_keys=True) == (
            FIXTURE["expected_canonical_json"]
        )

    def test_non_ascii_is_escaped_so_drift_would_change_the_bytes(self):
        """ensure_ascii=True is load-bearing for the non-ASCII fixture text."""
        payload = schema3_payload(FIXTURE)
        escaped = FIXTURE["expected_canonical_json"]
        unescaped = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        assert "\\u00e9" in escaped
        assert "café" not in escaped
        assert "café" in unescaped
        assert escaped != unescaped

    def test_fixture_text_change_changes_the_digest(self):
        payload = schema3_payload(FIXTURE)
        original = hashlib.sha256(
            canonical_json(payload).encode("utf-8")
        ).hexdigest()

        perturbed = json.loads(json.dumps(FIXTURE, ensure_ascii=False))
        perturbed["acceptance_criteria"][0]["text"] += " (perturbed)"
        changed = hashlib.sha256(
            canonical_json(schema3_payload(perturbed)).encode("utf-8")
        ).hexdigest()

        assert changed != original

    def test_row_order_status_and_metadata_sensitivity(self):
        baseline = hashlib.sha256(
            canonical_json(schema3_payload(FIXTURE)).encode("utf-8")
        ).hexdigest()

        def digest_with(mutate):
            clone = json.loads(json.dumps(FIXTURE, ensure_ascii=False))
            mutate(clone)
            return hashlib.sha256(
                canonical_json(schema3_payload(clone)).encode("utf-8")
            ).hexdigest()

        # Current text and status are hashed.
        assert digest_with(
            lambda f: f["acceptance_criteria"][2].__setitem__("status", "met")
        ) != baseline
        # Order is hashed (rows are an ordered list).
        assert digest_with(
            lambda f: f["acceptance_criteria"].reverse()
        ) != baseline
        # Modification metadata is not part of the digest.
        assert digest_with(
            lambda f: f["acceptance_criteria"][1].__setitem__(
                "original_text", "different original wording"
            )
        ) == baseline


class TestCanonicalJsonReference:
    """The reference must match json.dumps for the escaping forms we rely on."""

    @pytest.mark.parametrize(
        "value",
        [
            "café",
            "über",
            "AC ✅",
            'quote " and backslash \\',
            "line\nbreak\ttab",
            "control \x00\x01\x1f",
            "emoji 😀 plane-2",
            ["z", "a", {"b": 2, "a": 1}],
            {"nested": {"z": None, "a": True}},
            {"b": [1, 2], "a": "x"},
        ],
    )
    def test_reference_matches_json_dumps(self, value):
        expected = json.dumps(value, sort_keys=True)
        assert canonical_json(value) == expected
        assert json.loads(canonical_json(value)) == value

    def test_reference_rejects_unsupported_types(self):
        with pytest.raises(TypeError):
            canonical_json(object())


# ===========================================================================
# AC2 — schema-aware marker helper + ac show fake-runner builder
# ===========================================================================


class TestFingerprintMarkerHelper:
    def test_declares_both_transition_schemas(self):
        assert AUDIT_CONTENT_FINGERPRINT_PREFIXES == {
            2: "Audit content fingerprint (v2): ",
            3: "Audit content fingerprint (v3): ",
        }
        assert AUDIT_CONTENT_FINGERPRINT_LATEST_SCHEMA == 3

    def test_prefix_selects_the_declared_schema(self):
        assert audit_content_fingerprint_prefix(2).endswith("(v2): ")
        assert audit_content_fingerprint_prefix(3).endswith("(v3): ")
        assert audit_content_fingerprint_prefix(2) != (
            audit_content_fingerprint_prefix(3)
        )

    @pytest.mark.parametrize("schema", [1, 4, "not-a-schema", None])
    def test_out_of_set_schema_is_rejected(self, schema):
        with pytest.raises(ValueError):
            audit_content_fingerprint_prefix(schema)

    def test_audit_show_response_marks_the_declared_schema(self):
        v2 = audit_show_response(
            ready_to_close=True, fingerprint="a" * 64, schema=2
        )
        v3 = audit_show_response(
            ready_to_close=True, fingerprint="b" * 64, schema=3
        )

        assert "Audit content fingerprint (v2): " + "a" * 64 in (
            json.loads(v2.stdout)["audit"]["rawOutput"]
        )
        assert "Audit content fingerprint (v3): " + "b" * 64 in (
            json.loads(v3.stdout)["audit"]["rawOutput"]
        )


class TestAcShowFakeRunner:
    ITEM = "SA-0MX1UQJQ1007PEST"
    DESCRIPTION = "## Acceptance Criteria\n- Prose criterion\n"

    def test_table_rows_drive_the_shared_reader(self):
        calls: list[list[str]] = []
        inner = make_ac_show_runner(
            work_item_id=self.ITEM,
            description=self.DESCRIPTION,
        )

        def runner(cmd):
            calls.append([str(token) for token in cmd])
            return inner(cmd)

        rows = fetch_acceptance_criteria(self.ITEM, runner=runner)

        assert [row["source"] for row in rows] == ["table"] * len(rows)
        assert rows[0]["id"] == "SA-A0001"
        # The table path is a single read: no description fallback.
        assert all("ac" in call for call in calls)
        assert not any("show" in call and "ac" not in call for call in calls)

    def test_empty_table_falls_back_to_prose(self):
        calls: list[list[str]] = []
        inner = make_ac_show_runner(
            rows=[],
            work_item_id=self.ITEM,
            description=self.DESCRIPTION,
        )

        def runner(cmd):
            calls.append([str(token) for token in cmd])
            return inner(cmd)

        rows = fetch_acceptance_criteria(self.ITEM, runner=runner)

        assert [row["text"] for row in rows] == ["Prose criterion"]
        assert all(row["source"] == "prose" for row in rows)
        # Empty table first, then the description fallback.
        assert any("ac" in call for call in calls)
        assert any("show" in call and "ac" not in call for call in calls)

    def test_unknown_subcommand_falls_back_to_prose(self):
        runner = make_ac_show_runner(
            work_item_id=self.ITEM,
            description=self.DESCRIPTION,
            support_ac=False,
        )

        rows = fetch_acceptance_criteria(self.ITEM, runner=runner)

        assert [row["text"] for row in rows] == ["Prose criterion"]
        assert all(row["source"] == "prose" for row in rows)

    def test_responses_have_the_completed_process_surface(self):
        for response in (
            ac_show_response(),
            ac_show_response([]),
            unknown_ac_subcommand_response(),
        ):
            assert hasattr(response, "stdout")
            assert hasattr(response, "stderr")
            assert hasattr(response, "returncode")

    def test_ac_show_response_serialises_the_table_payload(self):
        response = ac_show_response([], work_item_id=self.ITEM)
        payload = json.loads(response.stdout)
        assert response.returncode == 0
        assert payload["success"] is True
        assert payload["workItemId"] == self.ITEM
        assert payload["criteria"] == []
        assert payload["count"] == 0

    def test_unknown_subcommand_response_is_a_failure(self):
        response = unknown_ac_subcommand_response()
        assert response.returncode != 0
        assert response.stdout == ""
        assert "unknown command" in response.stderr

    def test_runner_only_reads(self):
        """The fake runner must never see a write verb."""
        runner = make_ac_show_runner(work_item_id=self.ITEM)
        calls: list[list[str]] = []

        def recording(cmd):
            calls.append([str(token) for token in cmd])
            return runner(cmd)

        fetch_acceptance_criteria(self.ITEM, runner=recording)

        write_verbs = {"add", "create", "update", "delete", "close", "comment"}
        for call in calls:
            assert not (write_verbs & set(call)), call


# ===========================================================================
# AC3 — ContextHub discovery never raises
# ===========================================================================


class TestContextHubDiscovery:
    def test_absent_repository_reports_unavailable_without_raising(
        self, tmp_path: Path
    ):
        availability = discover_context_hub(tmp_path / "does-not-exist")

        assert availability.available is False
        assert availability.repo_root is None
        assert "not found" in availability.reason

    def test_repository_without_build_or_tooling_is_unavailable(
        self, tmp_path: Path
    ):
        repo = tmp_path / "ContextHub"
        repo.mkdir()

        availability = discover_context_hub(
            repo, environ={"PATH": str(tmp_path / "empty-bin")}
        )

        assert availability.repo_root == repo
        assert availability.available is False
        assert availability.compiled_fingerprint is None
        assert availability.tsx is None
        assert availability.vitest is None
        assert availability.reason

    def test_compiled_build_is_reported(self, tmp_path: Path):
        repo = tmp_path / "ContextHub"
        dist = repo / "dist"
        dist.mkdir(parents=True)
        (dist / "audit-fingerprint.js").write_text("export const x = 1;\n")

        availability = discover_context_hub(
            repo, environ={"PATH": str(tmp_path / "empty-bin")}
        )

        assert availability.available is True
        assert availability.compiled_fingerprint == dist / "audit-fingerprint.js"

    def test_empty_compiled_build_is_not_treated_as_available(
        self, tmp_path: Path
    ):
        repo = tmp_path / "ContextHub"
        dist = repo / "dist"
        dist.mkdir(parents=True)
        (dist / "audit-fingerprint.js").write_text("")

        availability = discover_context_hub(
            repo, environ={"PATH": str(tmp_path / "empty-bin")}
        )

        assert availability.compiled_fingerprint is None
        assert availability.available is False

    def test_local_tsx_and_vitest_are_detected(self, tmp_path: Path):
        repo = tmp_path / "ContextHub"
        bin_dir = repo / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True)
        for name in ("tsx", "vitest"):
            tool = bin_dir / name
            tool.write_text("#!/bin/sh\n")
            tool.chmod(0o755)

        availability = discover_context_hub(
            repo, environ={"PATH": str(tmp_path / "empty-bin")}
        )

        assert availability.available is True
        assert availability.tsx == bin_dir / "tsx"
        assert availability.vitest == bin_dir / "vitest"

    def test_environ_override_locates_the_repository(self, tmp_path: Path):
        repo = tmp_path / "ContextHub"
        dist = repo / "dist"
        dist.mkdir(parents=True)
        (dist / "audit-fingerprint.js").write_text("x\n")

        availability = discover_context_hub(
            environ={"CONTEXTHUB_DIR": str(repo), "PATH": ""}
        )

        assert availability.repo_root == repo
        assert availability.available is True

    def test_path_that_is_a_file_never_raises(self, tmp_path: Path):
        not_a_dir = tmp_path / "ContextHub"
        not_a_dir.write_text("not a directory\n")

        availability = discover_context_hub(not_a_dir)

        assert availability.available is False
        assert availability.repo_root is None

    def test_as_dict_is_json_serialisable(self, tmp_path: Path):
        availability = discover_context_hub(tmp_path / "missing")
        payload = availability.as_dict()
        assert payload["available"] is False
        assert json.loads(json.dumps(payload)) == payload

    def test_host_repository_shape_is_reported_when_present(self):
        """On this host ContextHub may or may not be present; never raise."""
        availability = discover_context_hub()
        # The helper always returns a structured result; the parity test
        # decides whether to skip on it.
        assert isinstance(availability.as_dict(), dict)
        if availability.repo_root is not None:
            assert availability.repo_root.is_dir()


class TestSharedConftestFixtures:
    """The session-scoped fixtures later schema-3 children consume."""

    def test_schema3_fingerprint_fixture_is_the_recorded_payload(
        self, schema3_fingerprint_fixture
    ):
        assert schema3_fingerprint_fixture == FIXTURE

    def test_context_hub_availability_fixture_is_a_structured_result(
        self, context_hub_availability
    ):
        assert context_hub_availability.as_dict() == (
            discover_context_hub().as_dict()
        )


def test_fixture_path_exists():
    assert SCHEMA3_FIXTURE_PATH == (
        Path(__file__).resolve().parent
        / "fixtures"
        / "audit-fingerprint-schema3.json"
    )
    assert SCHEMA3_FIXTURE_PATH.is_file()
