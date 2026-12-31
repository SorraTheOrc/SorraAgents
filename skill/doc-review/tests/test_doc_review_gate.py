"""Tests for the commit gate (build → changed-scope tests) and dev push.

AC SA-A0MXUHO7MN004VC76: the default run commits its documentation edits with
a work-item association and pushes them to ``dev`` — but never without a clean
build and a passing changed-scope test gate.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import doc_review
import pytest
from doc_review_fixtures import write


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def _repo(tmp_path: Path) -> Path:
    write(tmp_path, "README.md", "# Hub\n\nThe color is red.\n")
    return tmp_path


def _identity_tokens(argv: list[str]) -> list[str]:
    """Reduce *argv* to matchable command-identity tokens.

    Absolute-path tokens (the interpreter, script paths, project roots)
    contribute only their basename, so filesystem noise — e.g. a worktree
    slug such as ``…-commit-…`` embedded in ``run_tests.py``'s script path —
    can never collide with a command word. Non-path tokens (git subcommands,
    flags, npm arguments and the ``HEAD:refs/heads/dev`` refspec) match as
    before.
    """
    return [Path(token).name if Path(token).is_absolute() else token for token in argv]


class RecordingRunner:
    """Records every argv it is asked to run and replays scripted verdicts."""

    def __init__(self, failures: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.failures = failures or {}

    def __call__(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        head = _identity_tokens(argv[:4])
        for marker, code in self.failures.items():
            if any(marker in token for token in head):
                return _proc(f"failure for {marker}", returncode=code, stderr="boom")
        return _proc("")

    def sequence(self, *needles: str) -> list[str]:
        """Return the index of the first call whose argv contains *needle*."""
        for index, argv in enumerate(self.calls):
            head = " ".join(_identity_tokens(argv[:4]))
            if any(needle in head for needle in needles):
                return index
        raise AssertionError(f"no call matching {needles} in {self.calls}")


def test_build_runs_before_tests_and_tests_before_commit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    write(root, "package.json", json.dumps({"scripts": {"build": "echo built"}}))
    runner = RecordingRunner()

    doc_review.run_commit_gate(root, ["README.md"], runner=runner)

    build = runner.sequence("run", "build")
    tests = runner.sequence("--scope")
    assert build < tests
    # The gate itself never commits: commit_edits owns the commit.
    assert not any("commit" in argv for argv in runner.calls)


def test_changed_scope_tests_are_the_only_test_scope_used(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner()

    doc_review.run_commit_gate(root, ["README.md"], runner=runner)

    test_call = next(argv for argv in runner.calls if "run_tests.py" in " ".join(argv))
    assert "--scope" in test_call and "changed" in test_call
    assert "--full" not in test_call


def test_build_is_skipped_when_the_project_declares_no_build_script(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner()

    result = doc_review.run_commit_gate(root, ["README.md"], runner=runner)

    assert result["build"]["skipped"] is True
    assert not any("npm" in argv for argv in runner.calls)
    assert result["success"] is True


def test_build_failure_blocks_the_gate(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    write(root, "package.json", json.dumps({"scripts": {"build": "echo built"}}))
    runner = RecordingRunner(failures={"build": 1})

    with pytest.raises(doc_review.DocReviewError) as excinfo:
        doc_review.run_commit_gate(root, ["README.md"], runner=runner)

    assert "build" in str(excinfo.value).lower()
    # A red build must not reach the test runner.
    assert not any("run_tests.py" in " ".join(argv) for argv in runner.calls)


def test_test_gate_failure_blocks_the_gate(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner(failures={"run_tests.py": 1})

    with pytest.raises(doc_review.DocReviewError) as excinfo:
        doc_review.run_commit_gate(root, ["README.md"], runner=runner)

    assert "test" in str(excinfo.value).lower()


def test_missing_test_runner_fails_closed(tmp_path: Path, monkeypatch) -> None:
    root = _repo(tmp_path)
    monkeypatch.setattr(
        doc_review, "test_runner_path", lambda: root / "absent" / "run_tests.py"
    )

    with pytest.raises(doc_review.DocReviewError) as excinfo:
        doc_review.run_commit_gate(root, ["README.md"], runner=RecordingRunner())

    assert "run_tests.py" in str(excinfo.value)


def test_commit_edits_runs_the_gate_before_committing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner()

    result = doc_review.commit_edits(
        root, ["README.md"], "SA-0REVIEW009", release=False, git_runner=runner
    )

    assert result is not None
    gate = runner.sequence("run_tests.py")
    commit = runner.sequence("commit")
    assert runner.sequence("add") < gate < commit


def test_worktree_slug_in_command_paths_cannot_hijack_matching(tmp_path: Path) -> None:
    """Regression for SA-0MYAXR5EY0084N7H: command matching must ignore path noise.

    When the suite runs inside an implementation worktree, the test-runner
    argv embeds the worktree checkout path as the ``run_tests.py`` script
    argument. A worktree slug containing a command word (e.g. "commit") used
    to make ``sequence("commit")`` resolve to the ``run_tests.py`` call and a
    scripted ``commit`` failure to inject into it. Matching reduces absolute
    path tokens to their basename, so the ordering assertion and failure
    injection resolve to the real ``git commit`` call.
    """
    runner = RecordingRunner(failures={"commit": 1})
    worktree = tmp_path / "wl-SA-0REVIEW0000-test-failure-commit-leaves-no-dirty-main"

    runner(["git", "add", "--", "README.md"])
    runner(
        [
            sys.executable,
            str(worktree / "skill" / "test" / "scripts" / "run_tests.py"),
            "--scope",
            "changed",
            "--json",
            "--project-root",
            str(tmp_path),
        ]
    )
    commit_proc = runner(["git", "commit", "-m", "SA-0REVIEW0000: docs"])

    # The "commit" failure marker hits the real git commit call, not the
    # run_tests.py invocation whose script path embeds the word "commit".
    assert commit_proc.returncode == 1
    assert runner.sequence("add") < runner.sequence("run_tests.py") < runner.sequence("commit")


def test_commit_edits_does_not_commit_when_the_gate_is_red(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner(failures={"run_tests.py": 1})

    with pytest.raises(doc_review.DocReviewError):
        doc_review.commit_edits(
            root, ["README.md"], "SA-0REVIEW010", release=False, git_runner=runner
        )

    assert not any("commit" in argv for argv in runner.calls)


def test_nothing_to_change_skips_the_gate(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner()

    assert (
        doc_review.commit_edits(
            root, [], "SA-0REVIEW011", release=False, git_runner=runner
        )
        is None
    )
    assert runner.calls == []


def test_push_to_dev_follows_the_commit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner()

    result = doc_review.commit_and_push(
        root, ["README.md"], "SA-0REVIEW012", release=False, git_runner=runner
    )

    assert result["commit"]["hash"] == ""
    push = runner.sequence("refs/heads/dev")
    assert push > runner.sequence("commit")
    assert result["push"]["pushed"] is True


def test_release_mode_leaves_the_dev_push_to_ship(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner()

    result = doc_review.commit_and_push(
        root, ["README.md"], "SA-0REVIEW013", release=True, git_runner=runner
    )

    assert result["push"] == {
        "pushed": False,
        "reason": "release mode: the ship documentation gate owns the dev push",
    }
    assert not any("push" in argv for argv in runner.calls)


def test_push_failure_fails_the_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = RecordingRunner(failures={"push": 1})

    with pytest.raises(doc_review.DocReviewError) as excinfo:
        doc_review.commit_and_push(
            root, ["README.md"], "SA-0REVIEW014", release=False, git_runner=runner
        )

    assert "push" in str(excinfo.value).lower()


class _NullLifecycle:
    def __init__(self, work_item_id, **kwargs) -> None:
        self.work_item_id = work_item_id

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_main_records_the_commit_and_push_on_the_report(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    root = _repo(tmp_path)
    seen: list[tuple[list[str], bool]] = []

    def fake_commit_and_push(root_, files, work_item_id, *, release, git_runner=None):
        seen.append((list(files), bool(release)))
        return {
            "commit": {"hash": "feedface", "message": "m", "files": list(files)},
            "push": {"pushed": True, "branch": "dev", "hash": "feedface"},
        }

    monkeypatch.setattr(doc_review, "commit_and_push", fake_commit_and_push)

    def wl_runner(argv):
        if argv[:2] == ["wl", "create"]:
            return _proc(json.dumps({"workItem": {"id": "SA-0REVIEW015"}}))
        return _proc("{}")

    class RecordingAuthor:
        def complete(self, prompt, **kwargs):
            return '{"edits": []}'

    code = doc_review.main(
        ["--release", "--json", "--root", str(root), "--stages", "conciseness"],
        wl_runner=wl_runner,
        git_runner=RecordingRunner(),
        author_client=RecordingAuthor(),
        status_lifecycle_factory=_NullLifecycle,
        env={},
    )

    assert code == 0
    assert seen == [(["README.md"], True)]
    report = json.loads(capsys.readouterr().out)
    assert report["commit"]["hash"] == "feedface"
    assert report["push"]["pushed"] is True