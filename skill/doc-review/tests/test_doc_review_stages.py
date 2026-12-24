"""Tests for the staged review orchestration and stage detectors."""

from __future__ import annotations

from pathlib import Path

import doc_review
import llm_author
import pytest
from doc_review_fixtures import build_clean_repo, write, write_extension


class ExplodingClient:
    """An author client that fails the test if any call is attempted."""

    def complete(self, *args, **kwargs):  # pragma: no cover - assertion path
        raise AssertionError("author model must not be called in this scenario")


def test_stage_catalogue_has_at_least_five_stable_stages() -> None:
    assert len(doc_review.STAGE_IDS) >= 5
    assert doc_review.STAGE_IDS == (
        "structure",
        "completeness",
        "duplication",
        "conciseness",
        "accuracy",
        "developer-docs",
    )
    for stage in doc_review.STAGE_IDS:
        definition = doc_review.STAGE_DEFINITIONS[stage]
        assert definition["inspects"]
        assert definition["evidence"]
        assert definition["severity"]


def test_clean_repository_has_no_findings(tmp_path: Path) -> None:
    build_clean_repo(tmp_path)

    report = doc_review.run_review(
        tmp_path,
        report_only=True,
        env={},
        now="2026-12-19T00:00:00Z",
    )

    assert report["summary"]["findings"] == 0, report["summary"]
    assert report["summary"]["verdicts"]["documented"] == 1
    assert report["changed"] is False
    assert report["metadata"]["mode"] == "report-only"
    assert report["metadata"]["model"] == {
        "model": "Local Proxy/author",
        "source": "default",
    }


def test_completeness_classifies_all_four_verdicts(tmp_path: Path) -> None:
    build_clean_repo(tmp_path)
    # partial: linked from README but no developer reference.
    write(tmp_path, "skill/partial-skill/SKILL.md", "# Partial\n")
    with (tmp_path / "README.md").open("a", encoding="utf-8") as fh:
        fh.write("- [partial-skill](docs/widget.md): partially documented.\n")
    # missing: no documentation mentions it.
    write(tmp_path, "skill/ghost-skill/SKILL.md", "# Ghost\n")
    # not-applicable: explicitly waived with a reason in the extension.
    write(tmp_path, "skill/internal-tool/SKILL.md", "# Internal\n")
    write_extension(
        tmp_path,
        {
            "not_applicable": [
                {"id": "skill:internal-tool", "reason": "internal maintenance tool"}
            ]
        },
    )

    report = doc_review.run_review(
        tmp_path, stages=["completeness"], report_only=True, env={}
    )

    verdicts = {v["id"]: v for v in report["completeness"]["verdicts"]}
    assert verdicts["skill:widget"]["verdict"] == "documented"
    assert verdicts["skill:widget"]["evidence"]["file"] == "README.md"
    assert verdicts["skill:partial-skill"]["verdict"] == "partial"
    assert "developer-reference" in verdicts["skill:partial-skill"]["reason"]
    assert verdicts["skill:ghost-skill"]["verdict"] == "missing"
    assert verdicts["skill:internal-tool"]["verdict"] == "not-applicable"
    assert verdicts["skill:internal-tool"]["reason"] == "internal maintenance tool"
    findings = report["stages"]["completeness"]["findings"]
    assert any(f["rule_id"] == "REQ-CAP-01" for f in findings)
    assert any(f["rule_id"] == "REQ-CAP-03" for f in findings)


def test_structure_stage_flags_layout_defects(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        (
            "# Hub\n\n"
            "[deep](docs/a/b/c/deep.md) "
            "[dated](docs/2024-01-01-note.md) "
            "[camel](docs/BadName.md) "
            "[abs](/etc/hosts)\n"
        ),
    )
    write(tmp_path, "docs/a/b/c/deep.md", "# Deep\n")
    write(tmp_path, "docs/2024-01-01-note.md", "# Dated\n")
    write(tmp_path, "docs/BadName.md", "# Bad\n")
    write(tmp_path, "docs/orphan.md", "# Orphan\n")

    report = doc_review.run_review(
        tmp_path, stages=["structure"], report_only=True, env={}
    )
    rule_ids = {f["rule_id"] for f in report["stages"]["structure"]["findings"]}
    assert "LAYOUT-04" in rule_ids
    assert "LAYOUT-03" in rule_ids
    assert "LAYOUT-05" in rule_ids
    assert "LAYOUT-06" in rule_ids


def test_duplication_stage_and_allow_list(tmp_path: Path) -> None:
    block = (
        "This paragraph is intentionally long enough to exceed the minimum "
        "character threshold for a duplicated documentation block.\n"
        "It appears verbatim in two documents.\n"
        "Line three of the duplicated block.\n"
        "Line four of the duplicated block.\n"
    )
    write(tmp_path, "README.md", "# Hub\n\n[a](docs/a.md) [b](docs/b.md)\n")
    write(tmp_path, "docs/a.md", f"# A\n\n{block}")
    write(tmp_path, "docs/b.md", f"# B\n\n{block}")

    report = doc_review.run_review(
        tmp_path, stages=["duplication"], report_only=True, env={}
    )
    findings = report["stages"]["duplication"]["findings"]
    assert findings and findings[0]["rule_id"] == "STYLE-FORB-01"
    assert "canonical" in findings[0]["message"]

    write_extension(
        tmp_path,
        {"allow_duplicates": [{"file": "docs/b.md", "reason": "mirrored on purpose"}]},
    )
    allowed = doc_review.run_review(
        tmp_path, stages=["duplication"], report_only=True, env={}
    )
    assert allowed["stages"]["duplication"]["findings"] == []


def test_conciseness_stage_flags_length_and_us_spelling(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        (
            "# Hub\n\n"
            "One. Two. Three. Four. Five. Six.\n\n"
            "The color is red.\n"
        ),
    )
    report = doc_review.run_review(
        tmp_path, stages=["conciseness"], report_only=True, env={}
    )
    findings = report["stages"]["conciseness"]["findings"]
    rules = {f["rule_id"] for f in findings}
    assert "STYLE-LEN-02" in rules
    assert "STYLE-LANG-01" in rules
    spelling = next(f for f in findings if f["rule_id"] == "STYLE-LANG-01")
    assert spelling["proposed_edit"]["new_text"] == "colour"


def test_accuracy_stage_flags_missing_links_and_anchors(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        "# Hub\n\n[missing](docs/nope.md) [anchor](docs/a.md#nope)\n",
    )
    write(tmp_path, "docs/a.md", "# A\n")
    report = doc_review.run_review(
        tmp_path, stages=["accuracy"], report_only=True, env={}
    )
    findings = report["stages"]["accuracy"]["findings"]
    assert len(findings) == 2
    assert all(f["rule_id"] in {"STYLE-REF-01", "LAYOUT-06"} for f in findings)


def test_developer_docs_stage_flags_banner_and_how_comments(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n\n[ref](docs/dev/thing.md)\n")
    write(tmp_path, "docs/dev/thing.md", "# Thing\n\n## Behaviour\n\nText.\n")
    write(
        tmp_path,
        "scripts/tool.py",
        "# Step 1: get the value\nvalue = 1\n",
    )
    report = doc_review.run_review(
        tmp_path, stages=["developer-docs"], report_only=True, env={}
    )
    findings = report["stages"]["developer-docs"]["findings"]
    rules = {f["rule_id"] for f in findings}
    assert "STYLE-META-01" in rules
    assert "STYLE-DOCS-01" in rules


def test_report_only_lists_edits_without_writing(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")
    report = doc_review.run_review(
        tmp_path,
        stages=["conciseness"],
        report_only=True,
        env={},
        author_client=ExplodingClient(),
    )
    assert report["edits"]
    assert report["changed"] is False
    assert report["changed_files"] == []
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == (
        "# Hub\n\nThe color is red.\n"
    )


def test_edit_mode_applies_edits_and_second_run_is_a_no_op(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")

    first = doc_review.run_review(
        tmp_path,
        stages=["conciseness"],
        env={},
        author_client=ExplodingClient(),
    )
    assert first["changed"] is True
    assert first["changed_files"] == ["README.md"]
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == (
        "# Hub\n\nThe colour is red.\n"
    )

    second = doc_review.run_review(
        tmp_path,
        stages=["conciseness"],
        env={},
        author_client=ExplodingClient(),
    )
    assert second["summary"]["findings"] == 0
    assert second["changed"] is False
    assert second["edits"] == []


def test_author_failure_restores_the_tree(tmp_path: Path) -> None:
    original = "# Hub\n\nOne. Two. Three. Four. Five. Six.\n"
    write(tmp_path, "README.md", original)

    class FailingClient:
        def complete(self, *args, **kwargs):
            raise llm_author.AuthorUnreachableError("author unreachable")

    with pytest.raises(llm_author.AuthorUnreachableError):
        doc_review.run_review(
            tmp_path,
            stages=["conciseness"],
            env={},
            author_client=FailingClient(),
        )
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == original


def test_edit_mode_applies_author_supplied_edit(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n\nOne. Two. Three. Four. Five. Six.\n")

    class FakeAuthor:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, prompt, **kwargs):
            self.calls += 1
            return (
                '{"edits": [{"file": "README.md", '
                '"old_text": "One. Two. Three. Four. Five. Six.", '
                '"new_text": "One short sentence."}]}'
            )

    client = FakeAuthor()
    report = doc_review.run_review(
        tmp_path,
        stages=["conciseness"],
        env={},
        author_client=client,
    )
    assert client.calls == 1
    assert report["changed_files"] == ["README.md"]
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == (
        "# Hub\n\nOne short sentence.\n"
    )


def test_edit_mode_accepts_markdown_fenced_author_json(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n\nOne. Two. Three. Four. Five. Six.\n")

    class FencedAuthor:
        def complete(self, prompt, **kwargs):
            return (
                "```json\n"
                '{"edits": [{"file": "README.md", '
                '"old_text": "One. Two. Three. Four. Five. Six.", '
                '"new_text": "One short sentence."}]}'
                "\n```\n"
                "No other changes needed."
            )

    report = doc_review.run_review(
        tmp_path,
        stages=["conciseness"],
        env={},
        author_client=FencedAuthor(),
    )
    assert report["changed_files"] == ["README.md"]
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == (
        "# Hub\n\nOne short sentence.\n"
    )


def test_edit_mode_accepts_prose_wrapped_author_json(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n\nOne. Two. Three. Four. Five. Six.\n")

    class ProseAuthor:
        def complete(self, prompt, **kwargs):
            return (
                "Here is the edit you asked for:\n"
                '{"edits": [{"file": "README.md", '
                '"old_text": "One. Two. Three. Four. Five. Six.", '
                '"new_text": "One short sentence."}]}'
                "\nI hope this helps."
            )

    report = doc_review.run_review(
        tmp_path,
        stages=["conciseness"],
        env={},
        author_client=ProseAuthor(),
    )
    assert report["changed_files"] == ["README.md"]
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == (
        "# Hub\n\nOne short sentence.\n"
    )


def test_non_json_author_response_still_raises(tmp_path: Path) -> None:
    original = "# Hub\n\nOne. Two. Three. Four. Five. Six.\n"
    write(tmp_path, "README.md", original)

    class GarbageAuthor:
        def complete(self, prompt, **kwargs):
            return "I cannot produce JSON for this request."

    with pytest.raises(llm_author.AuthorError) as excinfo:
        doc_review.run_review(
            tmp_path,
            stages=["conciseness"],
            env={},
            author_client=GarbageAuthor(),
        )
    assert "non-JSON edit payload" in str(excinfo.value)
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == original


def test_worklog_immutability_refuses_fingerprinted_field_mutations() -> None:
    forbidden = [
        ["wl", "update", "SA-1", "--title", "New title"],
        ["wl", "update", "SA-1", "--description", "New description"],
        ["wl", "update", "SA-1", "--acceptance-criteria", "New AC"],
        ["wl", "update", "SA-1", "--ac", "New AC"],
        ["wl", "ac", "edit", "SA-1", "row-1", "--text", "changed"],
        ["wl", "ac", "add", "SA-1", "--text", "new"],
        ["wl", "ac", "remove", "SA-1", "row-1"],
    ]
    allowed = [
        ["wl", "comment", "add", "SA-1", "--comment", "hi"],
        ["wl", "update", "SA-1", "--status", "in_progress"],
        ["wl", "show", "SA-1", "--json"],
        ["wl", "ac", "show", "SA-1", "--json"],
        ["wl", "create", "--title", "New task", "--issue-type", "task", "--json"],
    ]
    for argv in forbidden:
        assert doc_review.is_worklog_mutation_forbidden(argv), argv
    for argv in allowed:
        assert not doc_review.is_worklog_mutation_forbidden(argv), argv


def test_refused_worklog_mutation_never_reaches_the_worklog() -> None:
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(argv)
        raise AssertionError("runner must not be called for a refused command")

    with pytest.raises(doc_review.WorklogMutationRefused) as excinfo:
        doc_review.run_wl_immutable(
            ["wl", "update", "SA-1", "--description", "rewritten"], runner=runner
        )
    assert "content fingerprint" in str(excinfo.value)
    assert calls == []


def test_worktree_rule_and_release_exception(tmp_path: Path) -> None:
    assert doc_review.is_inside_worktree(tmp_path) is False
    release = doc_review.ensure_worktree(
        tmp_path, "SA-1", release=True, runner=None
    )
    assert release["exception"] is True

    class Proc:
        returncode = 1
        stdout = "boom"
        stderr = ""

    with pytest.raises(doc_review.WorktreeRequiredError):
        doc_review.ensure_worktree(
            tmp_path, "SA-1", release=False, runner=lambda argv: Proc()
        )

    nested = tmp_path / ".worklog" / "worktrees" / "wl-SA-1-thing"
    nested.mkdir(parents=True)
    assert doc_review.is_inside_worktree(nested) is True


def test_edits_cannot_escape_the_project_root(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Hub\n", encoding="utf-8")
    outside = tmp_path.parent / "outside-review-target.md"

    class EvilAuthor:
        def complete(self, *args, **kwargs):
            return (
                '{"edits": [{"file": "../outside-review-target.md", '
                '"old_text": "x", "new_text": "y"}]}'
            )

    write(tmp_path, "README.md", "# Hub\n\nOne. Two. Three. Four. Five. Six.\n")
    with pytest.raises(doc_review.DocReviewError):
        doc_review.run_review(
            tmp_path,
            stages=["conciseness"],
            env={},
            author_client=EvilAuthor(),
        )
    assert not outside.exists()
    assert "One. Two." in (tmp_path / "README.md").read_text(encoding="utf-8")
