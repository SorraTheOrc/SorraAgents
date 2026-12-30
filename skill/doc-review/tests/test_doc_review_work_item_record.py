"""Tests that a run records its scope and findings summary on the work item.

AC SA-A0MXUHO7MQ001N993: the skill takes an optional work-item id, creates one
(``--issue-type task``) when none is supplied, and records the review scope and
the findings summary on it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import doc_review
from doc_review_fixtures import write


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def _report() -> dict:
    return {
        "metadata": {
            "project_root": "/repo",
            "mode": "edit",
            "scope": "docs/dev",
            "stages": ["structure", "completeness"],
            "model": {"model": "Local Proxy/author", "source": "default"},
        },
        "summary": {
            "findings": 3,
            "by_severity": {"critical": 1, "major": 1, "minor": 1},
            "by_stage": {"structure": 2, "completeness": 1},
            "verdicts": {"documented": 4, "partial": 1, "missing": 2},
        },
        "changed_files": ["README.md"],
    }


def test_summary_comment_names_the_scope_and_the_finding_counts() -> None:
    comment = doc_review.render_work_item_summary(_report())

    assert "scope: docs/dev" in comment
    assert "stages: structure, completeness" in comment
    assert "findings: 3" in comment
    assert "critical 1" in comment and "major 1" in comment and "minor 1" in comment
    assert "structure=2" in comment and "completeness=1" in comment
    assert "documented=4" in comment and "missing=2" in comment


def test_summary_comment_records_an_unscoped_run() -> None:
    report = _report()
    report["metadata"]["scope"] = ""
    assert "scope: README.md (whole project)" in doc_review.render_work_item_summary(report)


def test_run_records_the_scope_and_summary_on_the_work_item() -> None:
    comments: list[str] = []

    def wl_runner(argv):
        argv = [str(a) for a in argv]
        if argv[:3] == ["wl", "comment", "add"]:
            comments.append(argv[argv.index("--comment") + 1])
        return _proc("{}")

    doc_review.record_run_on_work_item("SA-0REVIEW020", _report(), wl_runner=wl_runner)

    assert len(comments) == 1
    assert "scope: docs/dev" in comments[0]
    assert "findings: 3" in comments[0]


def test_record_run_never_mutates_a_fingerprinted_field() -> None:
    calls: list[list[str]] = []

    def wl_runner(argv):
        argv = [str(a) for a in argv]
        calls.append(argv)
        assert argv[:3] == ["wl", "comment", "add"], argv
        return _proc("{}")

    doc_review.record_run_on_work_item("SA-0REVIEW021", _report(), wl_runner=wl_runner)
    assert calls and not doc_review.is_worklog_mutation_forbidden(calls[0])


def test_record_run_is_skipped_for_a_report_only_run_without_an_item() -> None:
    report = _report()
    report["metadata"]["mode"] = "report-only"

    def wl_runner(argv):
        raise AssertionError("a report-only run with no work item must not call wl")

    assert (
        doc_review.record_run_on_work_item(None, report, wl_runner=wl_runner) is None
    )


def test_main_comments_the_scope_and_summary_on_the_item(
    tmp_path: Path, capsys
) -> None:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")
    comments: list[str] = []

    def wl_runner(argv):
        argv = [str(a) for a in argv]
        if argv[:3] == ["wl", "comment", "add"]:
            comments.append(argv[argv.index("--comment") + 1])
        return _proc("{}")

    class RecordingAuthor:
        def complete(self, prompt, **kwargs):
            return '{"edits": []}'

    class _NullLifecycle:
        def __init__(self, work_item_id, **kwargs) -> None:
            self.work_item_id = work_item_id

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    code = doc_review.main(
        [
            "SA-0REVIEW022",
            "--report-only",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
            "--path",
            "README.md",
        ],
        wl_runner=wl_runner,
        author_client=RecordingAuthor(),
        status_lifecycle_factory=_NullLifecycle,
        env={},
        now="2026-01-01T00:00:00Z",
    )

    assert code == 0
    capsys.readouterr()
    assert any("scope: README.md" in c and "findings:" in c for c in comments), comments