"""Tests: a zero-smell refactor report names which detectors ran.

Covers PH-0MXHE41L4007F9T7. The detection pipeline used to call
``detect_smells(..., llm_client=None)`` and drop the skipped LLM pass without
a word, so a scan whose every detector was inert reported as a clean scan:
``492 source files / 0 smells`` with no hint that nothing had executed.

Two behaviours are pinned here:

- the report carries an additive ``detectors`` section recording each pass as
  ``ran`` or ``skipped`` with a reason code, in both the ``--json`` report and
  the human-readable summary; and
- ``No code smells detected after auto-fix`` is reserved for a run in which at
  least one detector executed — otherwise the run says that no detector
  executed and names why.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from refactor import smell_detection as smell_mod
from refactor.scripts import refactor as refactor_mod

# The report keys that existed before this change and that other consumers
# (``workitem_creation.py``, the summary assertions in the older suites) read.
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

CLEAN_WORDING = "No code smells detected after auto-fix"


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    """An existing Python file, so the linter pass has a candidate."""
    path = tmp_path / "src" / "module.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 1\n")
    return path


@pytest.fixture
def linters_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every linter probe reports 'not available' (deterministic)."""
    monkeypatch.setattr(
        smell_mod,
        "probe_linter",
        lambda name: {"name": name, "available": False},
    )


@pytest.fixture
def linters_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every linter probe reports 'available' and the run finds nothing."""
    monkeypatch.setattr(
        smell_mod,
        "probe_linter",
        lambda name: {"name": name, "available": True},
    )
    monkeypatch.setattr(
        smell_mod,
        "_LINTER_RUNNERS",
        {
            name: (lambda root: {"findings": [], "fixes_applied": False})
            for name in ("ruff", "eslint")
        },
    )


def _run_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    files: list[str],
    *,
    config: dict | None = None,
    no_linter: bool = False,
    no_llm: bool = False,
) -> dict:
    """Run ``refactor_pipeline`` with only its git/auto-fix seams stubbed.

    ``run_smell_detection`` is deliberately left real: the per-pass state it
    records is the subject of these tests.
    """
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
    return refactor_mod.refactor_pipeline(
        config=config,
        no_linter=no_linter,
        no_llm=no_llm,
    )


class TestDetectorsReportSection:
    """AC1: the report records the state of each pass."""

    def test_report_carries_detectors_section(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_unavailable: None,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)])

        assert report["detectors"] == {
            "linter": {"ran": False, "reason": "linter_unavailable"},
            "llm": {"ran": False, "reason": "no_client"},
        }

    def test_detectors_section_is_additive(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_unavailable: None,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)])

        assert EXISTING_REPORT_KEYS <= set(report)
        assert report["summary"]["total_smells"] == 0
        assert report["success"] is True

    def test_detectors_section_is_json_serialisable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_unavailable: None,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)])

        assert json.loads(json.dumps(report["detectors"])) == report["detectors"]

    def test_ran_pass_records_its_finding_count(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_available: None,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)])

        assert report["detectors"]["linter"] == {"ran": True, "findings": 0}
        assert report["detectors"]["llm"] == {"ran": False, "reason": "no_client"}

    def test_no_files_to_analyse_still_reports_detector_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        linters_unavailable: None,
    ) -> None:
        report = _run_pipeline(monkeypatch, [])

        assert report["detectors"]["linter"] == {
            "ran": False,
            "reason": "no_matching_files",
        }
        assert report["detectors"]["llm"] == {
            "ran": False,
            "reason": "no_matching_files",
        }


class TestDistinguishableSkipReasons:
    """AC2: ``--no-llm`` never reads as 'no LLM configured'."""

    def test_no_llm_flag(self, monkeypatch, source_file, linters_unavailable) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)], no_llm=True)

        assert report["detectors"]["llm"] == {"ran": False, "reason": "no_llm"}

    def test_no_client_configured(
        self, monkeypatch, source_file, linters_unavailable
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)])

        assert report["detectors"]["llm"] == {"ran": False, "reason": "no_client"}

    def test_llm_rules_disabled(
        self, monkeypatch, source_file, linters_unavailable
    ) -> None:
        report = _run_pipeline(
            monkeypatch,
            [str(source_file)],
            config={"llm": {"enabled": False}},
        )

        assert report["detectors"]["llm"] == {
            "ran": False,
            "reason": "rules_disabled",
        }

    def test_all_three_reasons_differ(
        self, monkeypatch, source_file, linters_unavailable
    ) -> None:
        reasons = {
            _run_pipeline(monkeypatch, [str(source_file)], no_llm=True)["detectors"][
                "llm"
            ]["reason"],
            _run_pipeline(monkeypatch, [str(source_file)])["detectors"]["llm"]["reason"],
            _run_pipeline(
                monkeypatch,
                [str(source_file)],
                config={"llm": {"enabled": False}},
            )["detectors"]["llm"]["reason"],
        }

        assert reasons == {"no_llm", "no_client", "rules_disabled"}


class TestZeroSmellWording:
    """AC3: the clean wording is reserved for a run that executed a detector."""

    def test_no_detector_executed_replaces_the_clean_wording(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_unavailable: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Pinning case: ``--no-linter`` alone reached a vacuous clean."""
        with caplog.at_level(logging.INFO, logger="refactor.scripts.refactor"):
            report = _run_pipeline(
                monkeypatch, [str(source_file)], no_linter=True
            )

        assert report["summary"]["total_smells"] == 0
        assert CLEAN_WORDING not in caplog.text
        assert "No detector executed" in caplog.text
        assert "0 of 2 detectors ran" in caplog.text
        assert "linter_disabled" in caplog.text
        assert "no_client" in caplog.text

    def test_no_client_and_no_linter_is_not_a_clean_scan(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_unavailable: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A fully inert scan says so rather than reporting a clean run."""
        with caplog.at_level(logging.INFO, logger="refactor.scripts.refactor"):
            _run_pipeline(monkeypatch, [str(source_file)])

        assert CLEAN_WORDING not in caplog.text
        assert (
            "0 of 2 detectors ran: linter — linter_unavailable; llm — no_client"
            in caplog.text
        )

    def test_clean_wording_kept_when_a_detector_ran(
        self,
        monkeypatch: pytest.MonkeyPatch,
        source_file: Path,
        linters_available: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="refactor.scripts.refactor"):
            _run_pipeline(monkeypatch, [str(source_file)])

        assert CLEAN_WORDING in caplog.text
        assert "No detector executed" not in caplog.text


class TestHumanAndJsonOutput:
    """AC1/AC2: both output surfaces carry the pipeline's detector state."""

    @staticmethod
    def _run_main(
        monkeypatch: pytest.MonkeyPatch, argv: list[str], report: dict
    ) -> None:
        """Run the CLI against an already-computed pipeline *report*."""
        monkeypatch.setattr(
            refactor_mod, "sync_worklog", lambda **kwargs: {"status": "skipped"}
        )
        monkeypatch.setattr(
            refactor_mod, "refactor_pipeline", lambda **kwargs: report
        )
        refactor_mod.main([*argv, "--no-sync"])

    @pytest.mark.parametrize(
        ("kwargs", "expected_reason"),
        [
            ({"no_llm": True}, "no_llm"),
            ({}, "no_client"),
            ({"config": {"llm": {"enabled": False}}}, "rules_disabled"),
        ],
    )
    def test_json_output_carries_detector_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        source_file: Path,
        linters_unavailable: None,
        kwargs: dict,
        expected_reason: str,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)], **kwargs)
        self._run_main(monkeypatch, ["--json"], report)

        payload = json.loads(capsys.readouterr().out)

        assert payload["detectors"]["llm"] == {
            "ran": False,
            "reason": expected_reason,
        }
        assert payload["detectors"]["linter"]["ran"] is False
        assert payload["success"] is True

    @pytest.mark.parametrize(
        ("kwargs", "expected_reason"),
        [
            ({"no_llm": True}, "no_llm"),
            ({}, "no_client"),
            ({"config": {"llm": {"enabled": False}}}, "rules_disabled"),
        ],
    )
    def test_human_summary_names_every_pass(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        source_file: Path,
        linters_unavailable: None,
        kwargs: dict,
        expected_reason: str,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)], **kwargs)
        self._run_main(monkeypatch, [], report)

        out = capsys.readouterr().out

        assert "Detectors:" in out
        assert "0 of 2 detectors ran" in out
        assert "linter — linter_unavailable" in out
        assert f"llm — {expected_reason}" in out

    def test_human_summary_marks_a_clean_scan_as_clean(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        source_file: Path,
        linters_available: None,
    ) -> None:
        report = _run_pipeline(monkeypatch, [str(source_file)])
        self._run_main(monkeypatch, [], report)

        out = capsys.readouterr().out

        assert "1 of 2 detectors ran" in out
        assert "linter — ran (0 findings)" in out
