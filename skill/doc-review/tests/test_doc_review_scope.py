"""Tests for the narrowed review scope (a named document or subtree).

AC SA-A0MXUHO7M30086I2Y: a no-argument run reviews the project from the root
``README.md``; an optional argument narrows the review to a named document or
subtree while keeping the same stages.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import doc_review
import link_graph
import pytest
from doc_review_fixtures import write


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def _repo(tmp_path: Path) -> Path:
    write(
        tmp_path,
        "README.md",
        "# Hub\n\n- [Widget](docs/widget.md)\n- [Widget reference](docs/dev/widget-reference.md)\n",
    )
    write(tmp_path, "docs/widget.md", "# Widget\n\nRun the widget.\n")
    write(tmp_path, "docs/dev/widget-reference.md", "# Widget reference\n\nContract.\n")
    write(tmp_path, "docs/dev/adr/0001-choice.md", "# Choice\n\nDecided.\n")
    return tmp_path


def test_no_scope_reviews_from_the_root_readme(tmp_path: Path) -> None:
    _repo(tmp_path)
    entry, corpus, scope = link_graph.resolve_scope(tmp_path, None)
    assert entry == "README.md"
    assert scope == ""
    assert "docs/widget.md" in corpus


def test_document_scope_narrows_the_entry_to_that_document(tmp_path: Path) -> None:
    _repo(tmp_path)
    entry, _, scope = link_graph.resolve_scope(tmp_path, "docs/dev/widget-reference.md")
    assert entry == "docs/dev/widget-reference.md"
    assert scope == "docs/dev/widget-reference.md"


def test_directory_scope_prefers_its_readme_and_restricts_the_corpus(
    tmp_path: Path,
) -> None:
    _repo(tmp_path)
    write(tmp_path, "docs/dev/README.md", "# Dev docs\n\n- [Reference](widget-reference.md)\n")
    entry, corpus, scope = link_graph.resolve_scope(tmp_path, "docs/dev")
    assert entry == "docs/dev/README.md"
    assert scope == "docs/dev"
    assert all(path.startswith("docs/dev/") for path in corpus)
    assert "README.md" not in corpus


def test_directory_scope_without_a_readme_picks_the_shallowest_document(
    tmp_path: Path,
) -> None:
    _repo(tmp_path)
    entry, corpus, _ = link_graph.resolve_scope(tmp_path, "docs/dev/adr")
    assert entry == "docs/dev/adr/0001-choice.md"
    assert corpus == ["docs/dev/adr/0001-choice.md"]


@pytest.mark.parametrize("bad", ["docs/absent.md", "missing-dir"])
def test_unusable_scope_raises(tmp_path: Path, bad: str) -> None:
    _repo(tmp_path)
    with pytest.raises(link_graph.ScopeError):
        link_graph.resolve_scope(tmp_path, bad)


def test_non_markdown_scope_is_rejected(tmp_path: Path) -> None:
    _repo(tmp_path)
    write(tmp_path, "LICENSE.txt", "All rights reserved.\n")
    with pytest.raises(link_graph.ScopeError):
        link_graph.resolve_scope(tmp_path, "LICENSE.txt")


def test_directory_scope_without_markdown_is_rejected(tmp_path: Path) -> None:
    _repo(tmp_path)
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "notes.txt").write_text("x", encoding="utf-8")
    with pytest.raises(link_graph.ScopeError):
        link_graph.resolve_scope(tmp_path, "empty")


def test_scoped_graph_keeps_the_same_stages_and_records_the_scope(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    report = doc_review.run_review(
        root, scope="docs/dev", report_only=True, env={}, now="2026-01-01T00:00:00Z"
    )
    assert report["metadata"]["stages"] == list(doc_review.STAGE_IDS)
    assert report["metadata"]["scope"] == "docs/dev"
    assert report["link_graph"]["scope"] == "docs/dev"
    assert report["link_graph"]["entry"] == "docs/dev/README.md" or report[
        "link_graph"
    ]["entry"] == "docs/dev/widget-reference.md"


def test_unscoped_graph_still_starts_at_the_root_readme(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    report = doc_review.run_review(
        root, report_only=True, env={}, now="2026-01-01T00:00:00Z"
    )
    assert report["metadata"]["scope"] == ""
    assert report["link_graph"]["entry"] == "README.md"


def test_cli_path_argument_narrows_the_review(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    code = doc_review.main(
        [
            "--report-only",
            "--json",
            "--root",
            str(root),
            "--path",
            "docs/dev/widget-reference.md",
        ],
        wl_runner=lambda argv: (_ for _ in ()).throw(
            AssertionError(f"report-only must not call wl: {argv}")
        ),
        env={},
        now="2026-01-01T00:00:00Z",
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metadata"]["scope"] == "docs/dev/widget-reference.md"


def test_cli_rejects_a_nonexistent_scope(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    code = doc_review.main(
        ["--report-only", "--json", "--root", str(root), "--path", "docs/nope.md"],
        env={},
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert "scope" in payload["error"].lower()