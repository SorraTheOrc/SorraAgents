"""Tests: the refactor scan report names every probed and skipped linter.

Covers SA-0MXAQVQJJ004ZT3J.  Before this change a linter that was missing,
unconfigured, or had no matching files was dropped silently, so a scan of 297
TypeScript files with no eslint could report ``0 smells`` in 0.19 s as if every
analyser had run.  The report now carries additive ``linters`` and ``skipped``
sections plus ``summary.linters_ran`` / ``summary.linters_skipped``, and the
human-readable output prints the same skip information with its reason.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from code_review.scripts import detection
from refactor import smell_detection as smell_mod
from refactor.scripts import refactor as refactor_mod

EXISTING_REPORT_KEYS = {
    "success",
    "session_files",
    "auto_fix",
    "smells_detected",
    "pre_existing_smells",
    "session_introduced_smells",
    "remediation",
    "summary",
    "timing",
}
EXISTING_SUMMARY_KEYS = {
    "files_analyzed",
    "auto_fixed",
    "total_smells",
    "session_introduced",
    "pre_existing",
    "work_items_created",
    "comments_injected",
}


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    detection.probe_cache_clear()
    yield
    detection.probe_cache_clear()


def _collector() -> dict[str, Any]:
    return {"linters": [], "skipped": []}


def _disabled_probe(name: str, project_root: object = None) -> dict[str, Any]:
    return {
        "name": name,
        "available": False,
        "source": None,
        "command": None,
        "reason": "linter_unavailable",
    }


def _available_probe(name: str, project_root: object = None) -> dict[str, Any]:
    return {
        "name": name,
        "available": True,
        "source": "path",
        "command": name,
        "reason": "path",
    }


def _skip_records(collector: dict[str, Any], linter: str) -> list[dict[str, Any]]:
    return [
        record
        for record in collector["skipped"]
        if record.get("linter") == linter
    ]


def _probe_records(collector: dict[str, Any], linter: str) -> list[dict[str, Any]]:
    return [
        record
        for record in collector["linters"]
        if record.get("linter") == linter
    ]


class TestLinterSkipRecords:
    """AC2/AC5: the collector records every skipped family and its reason."""

    def test_unavailable_linter_records_families_and_count(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = tmp_path / "src" / "app.ts"
        source.parent.mkdir()
        source.write_text("export const x = 1;\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)
        collector = _collector()

        findings = smell_mod.detect_linter_smells(
            files=[str(source)],
            linter_report=collector,
        )

        assert findings == []
        records = _skip_records(collector, "eslint")
        assert len(records) == 1
        assert records[0]["families"] == ["typescript", "javascript"]
        assert records[0]["files"] == 1
        assert records[0]["reason"] == "linter_unavailable"
        probe = _probe_records(collector, "eslint")
        assert probe[0]["status"] == "skipped"
        assert probe[0]["reason"] == "linter_unavailable"

    def test_no_matching_files_reason(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = tmp_path / "main.py"
        source.write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)
        collector = _collector()

        smell_mod.detect_linter_smells(
            files=[str(source)],
            linter_report=collector,
        )

        records = _skip_records(collector, "eslint")
        assert records
        assert records[0]["reason"] == "no_matching_files"
        assert records[0]["families"] == ["typescript", "javascript"]
        assert records[0]["files"] == 0

    def test_config_missing_reason(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = tmp_path / "app.ts"
        source.write_text("export const x = 1;\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _available_probe)
        monkeypatch.setattr(
            smell_mod,
            "_LINTER_RUNNERS",
            {
                "ruff": lambda root: {"findings": [], "fixes_applied": False},
                "eslint": lambda root: {
                    "findings": [],
                    "fixes_applied": False,
                    "skip": {"reason": "config_missing"},
                },
            },
        )
        collector = _collector()

        findings = smell_mod.detect_linter_smells(
            files=[str(source)],
            linter_report=collector,
        )

        assert findings == []
        records = _skip_records(collector, "eslint")
        assert records
        assert records[0]["reason"] == "config_missing"
        assert records[0]["files"] == 1
        probe = _probe_records(collector, "eslint")
        assert probe[0]["status"] == "skipped"
        assert probe[0]["reason"] == "config_missing"

    def test_linter_disabled_reason(
        self,
        tmp_path: Path,
    ) -> None:
        source = tmp_path / "main.py"
        source.write_text("x = 1\n", encoding="utf-8")
        collector = _collector()

        _, detectors = smell_mod.detect_smells_with_state(
            files=[str(source)],
            mode="llm",
            linter_report=collector,
        )

        assert detectors["linter"] == {"ran": False, "reason": "linter_disabled"}
        records = _skip_records(collector, "ruff")
        assert records
        assert records[0]["reason"] == "linter_disabled"
        assert records[0]["families"] == ["python"]
        assert records[0]["files"] == 1

    def test_detect_smells_forwards_collector(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The additive parameter on ``detect_smells`` reaches the linter pass."""
        source = tmp_path / "main.py"
        source.write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)
        collector = _collector()

        findings = smell_mod.detect_smells(
            files=[str(source)],
            mode="hybrid",
            linter_report=collector,
        )

        assert findings == []
        assert _skip_records(collector, "ruff")[0]["reason"] == "linter_unavailable"

    def test_report_without_collector_keeps_list_contract(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = tmp_path / "main.py"
        source.write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)

        assert smell_mod.detect_linter_smells([str(source)]) == []
        assert smell_mod.detect_smells([str(source)], mode="linter") == []


def _run_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    files: list[str],
    *,
    no_linter: bool = False,
) -> dict[str, Any]:
    monkeypatch.setattr(
        refactor_mod,
        "detect_session_files",
        lambda *args, **kwargs: {
            "changed": [],
            "untracked": [],
            "all_files": files,
        },
    )
    monkeypatch.setattr(
        refactor_mod,
        "auto_fix_files",
        lambda *args, **kwargs: {"fixes_applied": False, "fixed_findings": []},
    )
    monkeypatch.setattr(
        refactor_mod,
        "remediate_pre_existing",
        lambda *args, **kwargs: {
            "work_items_created": [],
            "comments_injected": 0,
            "comment_errors": 0,
        },
    )
    return refactor_mod.refactor_pipeline(no_linter=no_linter)


class TestReportSections:
    """AC1/AC4: the JSON report exposes probed and skipped linters additively."""

    def test_json_report_carries_sections_and_counters(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ts_source = tmp_path / "app.ts"
        ts_source.write_text("export const x = 1;\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)

        report = _run_pipeline(monkeypatch, [str(ts_source)])

        assert EXISTING_REPORT_KEYS <= set(report)
        assert EXISTING_SUMMARY_KEYS <= set(report["summary"])
        assert report["linters"]
        eslint_probe = [
            entry for entry in report["linters"] if entry["linter"] == "eslint"
        ]
        assert eslint_probe
        assert eslint_probe[0]["status"] == "skipped"
        assert eslint_probe[0]["reason"] == "linter_unavailable"
        assert eslint_probe[0]["source"] is None
        assert any(
            entry["linter"] == "eslint" and entry["reason"] == "linter_unavailable"
            for entry in report["skipped"]
        )
        assert report["summary"]["linters_ran"] == 0
        assert report["summary"]["linters_skipped"] == 2
        assert json.loads(json.dumps(report)) == report

    def test_counters_reflect_a_linter_that_ran(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = tmp_path / "main.py"
        source.write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _available_probe)
        monkeypatch.setattr(
            smell_mod,
            "_LINTER_RUNNERS",
            {
                "ruff": lambda root: {"findings": [], "fixes_applied": False},
                "eslint": lambda root: {"findings": [], "fixes_applied": False},
            },
        )

        report = _run_pipeline(monkeypatch, [str(source)])

        assert report["summary"]["linters_ran"] == 1
        # eslint has no matching files for a Python-only scan.
        assert report["summary"]["linters_skipped"] == 1
        ran = [
            entry
            for entry in report["linters"]
            if entry["linter"] == "ruff" and entry["status"] == "ran"
        ]
        assert ran

    def test_no_linter_flag_reports_linter_disabled(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = tmp_path / "main.py"
        source.write_text("x = 1\n", encoding="utf-8")

        report = _run_pipeline(monkeypatch, [str(source)], no_linter=True)

        reasons = {entry["reason"] for entry in report["skipped"]}
        assert "linter_disabled" in reasons
        assert report["summary"]["linters_ran"] == 0
        assert report["summary"]["linters_skipped"] == 2

    def test_no_files_to_analyse_reports_sections(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        report = _run_pipeline(monkeypatch, [])

        assert report["linters"] == []
        assert report["skipped"]
        assert {entry["reason"] for entry in report["skipped"]} == {
            "no_matching_files"
        }
        assert report["summary"]["linters_ran"] == 0
        assert report["summary"]["linters_skipped"] == 2

    def test_pipeline_merges_auto_fix_probes_without_double_counting(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ts_source = tmp_path / "app.ts"
        ts_source.write_text("export const x = 1;\n", encoding="utf-8")
        fix_probe = {
            "linter": "eslint",
            "families": ["typescript", "javascript"],
            "files": 1,
            "status": "skipped",
            "reason": "linter_unavailable",
            "source": None,
            "command": None,
            "phase": "auto_fix",
        }
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)
        monkeypatch.setattr(
            refactor_mod,
            "detect_session_files",
            lambda *args, **kwargs: {
                "changed": [],
                "untracked": [],
                "all_files": [str(ts_source)],
            },
        )
        monkeypatch.setattr(
            refactor_mod,
            "auto_fix_files",
            lambda files, dry_run=False, project_root=None: {
                "fixes_applied": False,
                "fixed_findings": [],
                "linters": [fix_probe],
                "skipped": [
                    {
                        "linter": "eslint",
                        "families": ["typescript", "javascript"],
                        "files": 1,
                        "reason": "linter_unavailable",
                        "phase": "auto_fix",
                    }
                ],
            },
        )
        monkeypatch.setattr(
            refactor_mod,
            "remediate_pre_existing",
            lambda *args, **kwargs: {
                "work_items_created": [],
                "comments_injected": 0,
                "comment_errors": 0,
            },
        )

        report = refactor_mod.refactor_pipeline()

        assert fix_probe in report["linters"]
        assert report["summary"]["linters_skipped"] == 2

    def test_auto_fix_probe_recorded_in_same_linters_section(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC1/minimal step 3: the pre-detection probe is auditable too."""
        monkeypatch.setattr(refactor_mod, "probe_linter", _disabled_probe)
        collector = _collector()

        refactor_mod._run_linter_fix(
            ["/tmp/app.ts"],
            "eslint",
            lambda files: ["eslint", *files],
            lambda raw: raw,
            linter_report=collector,
        )

        records = _probe_records(collector, "eslint")
        assert len(records) == 1
        assert records[0]["phase"] == "auto_fix"
        assert records[0]["status"] == "skipped"
        assert records[0]["reason"] == "linter_unavailable"


class TestHumanReport:
    """AC2: the human output names skipped families and the reason."""

    @staticmethod
    def _run_main(
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        report: dict[str, Any],
    ) -> str:
        monkeypatch.setattr(
            refactor_mod, "sync_worklog", lambda **kwargs: {"status": "skipped"}
        )
        monkeypatch.setattr(
            refactor_mod, "refactor_pipeline", lambda **kwargs: report
        )
        refactor_mod.main([*argv, "--no-sync"])
        return capsys.readouterr().out

    def test_human_report_prints_probed_and_skipped_reason(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        ts_source = tmp_path / "app.ts"
        ts_source.write_text("export const x = 1;\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)
        report = _run_pipeline(monkeypatch, [str(ts_source)])

        out = self._run_main(monkeypatch, capsys, [], report)

        assert "Linters probed:" in out
        assert "Skipped:" in out
        assert "eslint" in out
        assert "linter_unavailable" in out
        assert "typescript, javascript" in out
        assert "1 file(s) not linted" in out

    def test_json_output_carries_sections(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        ts_source = tmp_path / "app.ts"
        ts_source.write_text("export const x = 1;\n", encoding="utf-8")
        monkeypatch.setattr(smell_mod, "probe_linter", _disabled_probe)
        report = _run_pipeline(monkeypatch, [str(ts_source)])

        out = self._run_main(monkeypatch, capsys, ["--json"], report)
        payload = json.loads(out)

        assert "linters" in payload
        assert "skipped" in payload
        assert payload["summary"]["linters_ran"] == 0
        assert payload["summary"]["linters_skipped"] == 2
        assert any(
            entry["linter"] == "eslint"
            and entry["reason"] == "linter_unavailable"
            for entry in payload["skipped"]
        )
