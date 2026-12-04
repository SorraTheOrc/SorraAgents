"""Tests for the acceptance-criteria table fixtures and fake runner.

Covers the contract owned by **SA-0MWY74267003UVSD** (AC table fixtures and
fake runner), child of **SA-0MWXFFD9N0050SP5** (skills read the AC table):

* a migrated-store ``wl ac show <id> --json`` payload with one row per
  criterion (``id``, ``text``, ``position``, ``status`` and, for a ``modified``
  row, the original wording and justification);
* the three pre-migration failure modes — unknown subcommand, non-JSON output
  and non-zero exit;
* the fake subprocess runner is injectable at the **real** seams used by
  ``skill/shared/tree_coverage.py`` and
  ``skill/audit/scripts/audit_runner.py``, so no test spawns the real ``wl``
  binary;
* the prose fallback remains functional when ``wl ac`` is unavailable.

Related work item: SA-0MWY74267003UVSD
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT_FOR_TESTS = REPO_ROOT / "skill"
if str(_SKILLS_ROOT_FOR_TESTS) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT_FOR_TESTS))

import pytest
from audit.scripts import audit_runner
from shared import tree_coverage
from shared.tests import ac_table_fixtures as fx

ITEM = "SA-0MWY74267003UVSD"
PROSE_DESCRIPTION = (
    "## Goal\n\nSomething useful.\n\n"
    "## Acceptance Criteria\n"
    "- The build is green\n"
    "- The full suite is green on dev\n"
)


# ===========================================================================
# Migrated-store payload
# ===========================================================================


class TestMigratedPayload:
    """The migrated payload mirrors the producer's documented JSON shape."""

    def test_default_criteria_cover_every_status_and_are_ordered(self):
        rows = fx.default_criteria(ITEM)

        assert [row["status"] for row in rows] == list(fx.AC_STATUSES)
        assert [row["position"] for row in rows] == [0, 1, 2, 3]
        assert len({row["id"] for row in rows}) == len(rows)

    def test_payload_has_one_row_per_criterion_with_required_fields(self):
        payload = fx.migrated_payload(ITEM)

        assert payload["success"] is True
        assert payload["workItemId"] == ITEM
        assert payload["count"] == len(payload["criteria"])
        for row in payload["criteria"]:
            for field in ("id", "text", "position", "status"):
                assert field in row, f"row missing {field}: {row}"
            assert row["workItemId"] == ITEM
            assert row["status"] in fx.AC_STATUSES

    def test_modified_row_carries_original_text_and_justification(self):
        rows = fx.default_criteria(ITEM)
        modified = [row for row in rows if row["status"] == "modified"]
        others = [row for row in rows if row["status"] != "modified"]

        assert len(modified) == 1
        reader = fx.reader_row(modified[0])
        assert reader["original_text"]
        assert reader["justification"]
        assert reader["original_text"] != reader["text"]

        for row in others:
            reader = fx.reader_row(row)
            assert reader["original_text"] is None
            assert reader["justification"] is None

    def test_reader_row_normalises_producer_field_names(self):
        row = fx.ac_row(
            "Narrowed",
            0,
            status="modified",
            work_item_id=ITEM,
            original_text="Wide",
            justification="Scope moved",
        )

        assert fx.reader_row(row) == {
            "id": row["id"],
            "text": "Narrowed",
            "position": 0,
            "status": "modified",
            "original_text": "Wide",
            "justification": "Scope moved",
            "work_item_id": ITEM,
        }

    def test_invalid_status_and_incomplete_modification_are_rejected(self):
        with pytest.raises(ValueError):
            fx.ac_row("x", 0, status="done")
        with pytest.raises(ValueError):
            fx.ac_row("x", 0, status="modified", justification="why only")
        with pytest.raises(ValueError):
            fx.ac_row("x", 0, status="modified", original_text="old only")


# ===========================================================================
# Pre-migration failure fixtures
# ===========================================================================


class TestPreMigrationResponses:
    """Each pre-migration store state is reproducible and distinct."""

    def test_unknown_subcommand_reports_unknown_ac_on_stderr(self):
        proc = fx.pre_migration_response(fx.UNKNOWN_SUBCOMMAND)

        assert proc.returncode != 0
        assert "unknown command 'ac'" in proc.stderr
        assert proc.stdout == ""

    def test_non_json_output_is_not_parseable_json(self):
        proc = fx.pre_migration_response(fx.NON_JSON)

        assert proc.returncode == 0
        with pytest.raises(json.JSONDecodeError):
            json.loads(proc.stdout)

    def test_nonzero_exit_carries_json_error_and_fails(self):
        proc = fx.pre_migration_response(fx.NONZERO_EXIT)

        assert proc.returncode != 0
        assert json.loads(proc.stdout)["success"] is False

    def test_unknown_mode_is_rejected(self):
        with pytest.raises(ValueError):
            fx.pre_migration_response("partially_migrated")


# ===========================================================================
# Fake runner: migrated store
# ===========================================================================


class TestFakeRunnerMigrated:
    """The fake runner answers ``wl ac show`` and ordinary ``wl`` commands."""

    def test_ac_show_returns_the_migrated_payload(self):
        runner = fx.make_migrated_runner(ITEM)

        proc = runner(["wl", "ac", "show", ITEM, "--json"])

        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        assert payload["workItemId"] == ITEM
        assert payload["count"] == len(fx.AC_STATUSES)

    def test_injected_worklog_dir_flag_is_ignored(self):
        runner = fx.make_migrated_runner(ITEM)

        without_flag = runner(["wl", "ac", "show", ITEM, "--json"])
        with_flag = runner(
            ["wl", "--worklog-dir", "/tmp/fake/.worklog", "ac", "show", ITEM, "--json"]
        )

        assert with_flag.returncode == 0
        assert json.loads(with_flag.stdout) == json.loads(without_flag.stdout)

    def test_migrated_store_item_without_rows_returns_an_empty_table(self):
        """An empty table is not an error — the reader falls back to prose."""
        runner = fx.make_migrated_runner(ITEM, criteria=[])

        payload = json.loads(runner(["wl", "ac", "show", ITEM, "--json"]).stdout)

        assert payload["success"] is True
        assert payload["count"] == 0
        assert payload["criteria"] == []

    def test_show_and_children_are_served_from_the_in_memory_store(self):
        runner = fx.make_migrated_runner(ITEM)
        runner.set_description(ITEM, PROSE_DESCRIPTION)
        runner.set_children(ITEM, [{"id": "SA-CHILD", "title": "child"}])

        show = json.loads(runner(["wl", "show", ITEM, "--json"]).stdout)
        children = json.loads(
            runner(["wl", "show", ITEM, "--children", "--json"]).stdout
        )

        assert show["workItem"]["description"] == PROSE_DESCRIPTION
        assert children["children"] == [{"id": "SA-CHILD", "title": "child"}]

    def test_list_parent_serves_direct_children(self):
        """``wl list --parent`` is the form ``_wl_show_children`` reads."""
        runner = fx.make_migrated_runner(ITEM)
        runner.set_children(ITEM, [{"id": "SA-CHILD", "title": "child"}])

        proc = runner(["wl", "list", "--parent", ITEM, "--json"])

        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        assert payload["workItems"] == [{"id": "SA-CHILD", "title": "child"}]

    def test_list_parent_without_registered_children_is_empty(self):
        runner = fx.make_migrated_runner(ITEM)

        proc = runner(["wl", "list", "--parent", ITEM, "--json"])

        assert proc.returncode == 0
        assert json.loads(proc.stdout)["workItems"] == []

    def test_unhandled_command_fails_loudly(self):
        runner = fx.make_migrated_runner(ITEM)

        proc = runner(["wl", "doctor", "upgrade"])

        assert proc.returncode != 0
        assert "unhandled command" in proc.stderr

    def test_calls_are_recorded_for_assertions(self):
        runner = fx.make_migrated_runner(ITEM)

        runner(["wl", "ac", "show", ITEM, "--json"])

        assert runner.calls == [["wl", "ac", "show", ITEM, "--json"]]


# ===========================================================================
# Fake runner: pre-migration store + prose fallback
# ===========================================================================


class TestPreMigrationFallback:
    """An un-upgraded store keeps working through the description prose."""

    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_prose_fallback_yields_criteria_when_ac_is_unavailable(self, mode):
        runner = fx.make_pre_migration_runner(mode, ITEM, PROSE_DESCRIPTION)

        # The table read fails in the mode-specific way ...
        ac_proc = runner(["wl", "ac", "show", ITEM, "--json"])
        assert fx.pre_migration_response(mode).returncode == ac_proc.returncode

        # ... yet the production reader still returns the prose criteria.
        assert tree_coverage.extract_acs_from_item(ITEM, runner=runner) == [
            "The build is green",
            "The full suite is green on dev",
        ]

    def test_unknown_mode_is_rejected_by_the_runner_factory(self):
        with pytest.raises(ValueError):
            fx.make_pre_migration_runner("half_migrated", ITEM)


# ===========================================================================
# Real injection seams
# ===========================================================================


class TestTreeCoverageInjectionPoint:
    """The fixtures plug into ``tree_coverage``'s existing ``runner=`` seam."""

    def test_execute_subprocess_returns_the_fixture_payload(self):
        runner = fx.make_migrated_runner(ITEM)

        proc = tree_coverage._execute_subprocess(
            ["wl", "ac", "show", ITEM, "--json"], runner=runner
        )

        assert proc.returncode == 0
        assert json.loads(proc.stdout)["workItemId"] == ITEM

    def test_extract_acs_reads_prose_through_a_pre_migration_runner(self):
        runner = fx.make_pre_migration_runner(fx.NON_JSON, ITEM, PROSE_DESCRIPTION)

        assert tree_coverage.extract_acs_from_item(ITEM, runner=runner) == [
            "The build is green",
            "The full suite is green on dev",
        ]


class TestAuditRunnerInjectionPoint:
    """The fixtures plug into ``audit_runner._run_wl``'s ``runner`` seam."""

    def test_run_wl_returns_the_migrated_payload(self):
        runner = fx.make_migrated_runner(ITEM)

        payload = audit_runner._run_wl(
            runner,
            ["wl", "ac", "show", ITEM, "--json"],
            worklog_dir="/tmp/fake/.worklog",
        )

        assert payload["success"] is True
        assert payload["workItemId"] == ITEM
        assert len(payload["criteria"]) == len(fx.AC_STATUSES)
        # The runner saw the injected --worklog-dir flag and tolerated it.
        assert "--worklog-dir" in runner.raw_calls[0]
        assert runner.calls[0] == ["wl", "ac", "show", ITEM, "--json"]

    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_run_wl_raises_for_every_pre_migration_failure_mode(self, mode):
        runner = fx.make_pre_migration_runner(mode, ITEM)

        with pytest.raises(RuntimeError):
            audit_runner._run_wl(
                runner,
                ["wl", "ac", "show", ITEM, "--json"],
                worklog_dir="/tmp/fake/.worklog",
            )


# ===========================================================================
# Wiring helper
# ===========================================================================


class TestWireAcFixtures:
    """``wire_ac_fixtures`` adds AC behaviour to an existing fake runner."""

    def test_non_ac_commands_are_delegated_to_the_base_runner(self):
        delegated: list[list[str]] = []

        def base_runner(cmd):
            delegated.append(list(cmd))
            return fx.FakeCompletedProcess(
                stdout=json.dumps({"success": True, "workItem": {"id": ITEM}}),
                returncode=0,
            )

        runner = fx.wire_ac_fixtures(base_runner, work_item_id=ITEM)

        ac_proc = runner(["wl", "ac", "show", ITEM, "--json"])
        show_proc = runner(["wl", "show", ITEM, "--json"])

        assert json.loads(ac_proc.stdout)["criteria"]
        assert json.loads(show_proc.stdout)["workItem"]["id"] == ITEM
        assert delegated == [["wl", "show", ITEM, "--json"]]

    def test_pre_migration_wrapping_keeps_the_base_runner_readable(self):
        def base_runner(cmd):
            return fx.FakeCompletedProcess(
                stdout=json.dumps(
                    {
                        "success": True,
                        "workItem": {"id": ITEM, "description": PROSE_DESCRIPTION},
                    }
                ),
                returncode=0,
            )

        runner = fx.wire_ac_fixtures(
            base_runner, work_item_id=ITEM, mode=fx.NONZERO_EXIT
        )

        assert runner(["wl", "ac", "show", ITEM, "--json"]).returncode != 0
        assert tree_coverage.extract_acs_from_item(ITEM, runner=runner) == [
            "The build is green",
            "The full suite is green on dev",
        ]
