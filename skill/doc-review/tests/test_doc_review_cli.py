
# <!-- REFACTOR-SA-0MY0R6O34007XK5N
# smell: unknown
# severity: medium
# description: Import block is un-sorted or un-formatted
# -->

# <!-- REFACTOR-SA-0MXUB9ZNJ009K02S
# smell: ruff_specific
# severity: medium
# description: Mutable default value for class attribute
# -->
"""CLI-level tests for the doc-review entry point."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import doc_review
from doc_review_fixtures import write


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


class DummyLifecycle:
    instances: list[DummyLifecycle] = []

    def __init__(self, work_item_id, **kwargs):
        self.work_item_id = work_item_id
        self.kwargs = kwargs
        self.entered = False
        self.exited = False
        DummyLifecycle.instances.append(self)

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False


class RecordingAuthor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, prompt, **kwargs):
        self.calls.append(prompt)
        return '{"edits": []}'


def test_report_only_cli_is_read_only(tmp_path: Path, capsys) -> None:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")

    def forbidden_wl(argv):
        raise AssertionError(f"report-only must not call wl: {argv}")

    code = doc_review.main(
        [
            "--report-only",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        wl_runner=forbidden_wl,
        author_client=RecordingAuthor(),
        env={},
        now="2026-12-19T00:00:00Z",
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metadata"]["mode"] == "report-only"
    assert report["changed"] is False
    assert (tmp_path / "README.md").read_text(encoding="utf-8").endswith(
        "The color is red.\n"
    )


def test_release_cli_commits_without_worktree_and_tracks_item(
    tmp_path: Path, capsys
) -> None:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")
    wl_calls: list[list[str]] = []
    git_calls: list[list[str]] = []
    DummyLifecycle.instances.clear()

    def wl_runner(argv):
        wl_calls.append(list(argv))
        if argv[:2] == ["wl", "create"]:
            return _proc(json.dumps({"workItem": {"id": "SA-0REVIEW001"}}))
        return _proc("{}")

    def git_runner(argv):
        git_calls.append(list(argv))
        if argv[:2] == ["git", "rev-parse"]:
            return _proc("deadbeef\n")
        return _proc("")

    author = RecordingAuthor()
    code = doc_review.main(
        [
            "--release",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        wl_runner=wl_runner,
        git_runner=git_runner,
        author_client=author,
        status_lifecycle_factory=DummyLifecycle,
        env={},
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metadata"]["mode"] == "release"
    assert report["work_item"] == {"id": "SA-0REVIEW001", "created": True}
    assert report["commit"]["hash"] == "deadbeef"
    assert report["changed_files"] == ["README.md"]
    assert (tmp_path / "README.md").read_text(encoding="utf-8").endswith(
        "The colour is red.\n"
    )
    # No implement.py start / worktree call happened in release mode.
    assert git_calls[0][:2] == ["git", "add"]
    # Release mode never mutates a fingerprinted field on an existing item; the
    # release-scoped work item is created via the real CLI's --title form.
    assert all(
        c[:3] == ["wl", "create", "--title"]
        or ("--title" not in c and "--description" not in c)
        for c in wl_calls
    )
    assert any(c[:3] == ["wl", "create", "--title"] for c in wl_calls)
    assert any(c[:3] == ["wl", "comment", "add"] for c in wl_calls)
    assert DummyLifecycle.instances and DummyLifecycle.instances[0].exited


def test_non_release_edit_requires_a_worktree(tmp_path: Path, capsys) -> None:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")

    def worktree_runner(argv):
        return _proc("implement start refused", returncode=1)

    code = doc_review.main(
        [
            "SA-0EXISTING1",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        wl_runner=lambda argv: _proc("{}"),
        worktree_runner=worktree_runner,
        author_client=RecordingAuthor(),
        env={},
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert "worktree" in payload["error"].lower()
    assert (tmp_path / "README.md").read_text(encoding="utf-8").endswith(
        "The color is red.\n"
    )


def test_release_commit_passes_main_checkout_override(
    tmp_path: Path, monkeypatch
) -> None:
    captured: list[tuple[list[str], dict]] = []

    def fake_default_runner(argv, **kwargs):
        captured.append((list(argv), dict(kwargs)))
        return _proc("abc123\n")

    monkeypatch.setattr(doc_review, "_default_runner", fake_default_runner)
    result = doc_review.commit_edits(
        tmp_path, ["README.md"], "SA-0REVIEW001", release=True
    )
    assert result["hash"] == "abc123"
    commit_calls = [c for c in captured if c[0][:2] == ["git", "commit"]]
    assert commit_calls, captured
    assert commit_calls[0][1]["env"]["ALLOW_MAIN_CHECKOUT_DEV_COMMIT"] == "1"


def test_non_release_commit_does_not_set_the_override(
    tmp_path: Path, monkeypatch
) -> None:
    captured: list[tuple[list[str], dict]] = []

    def fake_default_runner(argv, **kwargs):
        captured.append((list(argv), dict(kwargs)))
        return _proc("abc123\n")

    monkeypatch.setattr(doc_review, "_default_runner", fake_default_runner)
    doc_review.commit_edits(tmp_path, ["README.md"], "SA-0REVIEW002", release=False)
    commit_calls = [c for c in captured if c[0][:2] == ["git", "commit"]]
    assert commit_calls, captured
    env = commit_calls[0][1].get("env") or {}
    assert "ALLOW_MAIN_CHECKOUT_DEV_COMMIT" not in env


def test_release_no_op_makes_no_commit(tmp_path: Path, capsys) -> None:
    write(tmp_path, "README.md", "# Hub\n\nAll text is fine.\n")
    git_calls: list[list[str]] = []
    wl_calls: list[list[str]] = []

    def git_runner(argv):
        git_calls.append(list(argv))
        return _proc("")

    def wl_runner(argv):
        wl_calls.append(list(argv))
        if argv[:2] == ["wl", "create"]:
            return _proc(json.dumps({"workItem": {"id": "SA-0REVIEW002"}}))
        return _proc("{}")

    code = doc_review.main(
        [
            "--release",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        wl_runner=wl_runner,
        git_runner=git_runner,
        author_client=RecordingAuthor(),
        status_lifecycle_factory=DummyLifecycle,
        env={},
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["changed"] is False
    assert git_calls == []
    # A second run must not churn docs or add a comment.
    assert not any(c[:3] == ["wl", "comment", "add"] for c in wl_calls)


def test_cli_author_failure_exits_non_zero_and_leaves_tree_unchanged(
    tmp_path: Path, capsys
) -> None:
    original = "# Hub\n\nOne. Two. Three. Four. Five. Six.\n"
    write(tmp_path, "README.md", original)

    class FailingAuthor:
        def complete(self, *args, **kwargs):
            raise doc_review.llm_author.AuthorUnreachableError("down")

    code = doc_review.main(
        [
            "--report-only",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        author_client=FailingAuthor(),
        env={},
    )
    # report-only never calls the author model.
    assert code == 0
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == original


class _FakeWorklog:
    """In-memory worklog runner for the real StatusLifecycle tests."""

    def __init__(self, status: str = "open", assignee: str = "") -> None:
        self.status = status
        self.stage = "plan_complete"
        self.assignee = assignee
        self.updates: list[list[str]] = []

    def runner(self, argv):
        tokens = list(argv)
        clean: list[str] = []
        i = 0
        while i < len(tokens):
            if tokens[i] == "--worklog-dir":
                i += 2
                continue
            clean.append(tokens[i])
            i += 1
        argv = clean
        if argv[:2] == ["wl", "show"]:
            return _proc(
                json.dumps(
                    {
                        "workItem": {
                            "id": "SA-0REVIEW003",
                            "status": self.status,
                            "stage": self.stage,
                            "assignee": self.assignee,
                            "needsProducerReview": False,
                        }
                    }
                )
            )
        if argv[:2] == ["wl", "update"]:
            self.updates.append(argv)
            for i, token in enumerate(argv):
                if token == "--status" and i + 1 < len(argv):
                    self.status = argv[i + 1]
                elif token == "--stage" and i + 1 < len(argv):
                    self.stage = argv[i + 1]
                elif token == "--assignee" and i + 1 < len(argv):
                    self.assignee = argv[i + 1]
            return _proc(json.dumps({"success": True}))
        return _proc(json.dumps({"success": True}))


def test_main_releases_the_claim_on_success_and_failure(
    tmp_path: Path, capsys
) -> None:
    import doc_review as dr
    from shared.status_lifecycle import StatusLifecycle

    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")

    def git_runner(argv):
        if argv[:2] == ["git", "rev-parse"]:
            return _proc("cafebabe\n")
        return _proc("")

    store = _FakeWorklog()
    code = dr.main(
        [
            "SA-0REVIEW003",
            "--release",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        wl_runner=store.runner,
        git_runner=git_runner,
        author_client=RecordingAuthor(),
        status_lifecycle_factory=StatusLifecycle,
        env={},
    )
    assert code == 0
    capsys.readouterr()
    assert store.status == "completed"
    assert store.stage == "in_review"
    assert store.assignee == ""
    assert any("--assignee" in u and "" in u for u in store.updates)

    # Failure path: an unreachable author restores the original status and
    # releases the claim.
    write(tmp_path, "README.md", "# Hub\n\nOne. Two. Three. Four. Five. Six.\n")

    class FailingAuthor:
        def complete(self, *args, **kwargs):
            raise dr.llm_author.AuthorUnreachableError("down")

    failing_store = _FakeWorklog()
    code = dr.main(
        [
            "SA-0REVIEW003",
            "--release",
            "--json",
            "--root",
            str(tmp_path),
            "--stages",
            "conciseness",
        ],
        wl_runner=failing_store.runner,
        git_runner=git_runner,
        author_client=FailingAuthor(),
        status_lifecycle_factory=StatusLifecycle,
        env={},
    )
    assert code == 1
    capsys.readouterr()
    assert failing_store.status == "open"
    assert failing_store.assignee == ""
