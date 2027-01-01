"""Regression tests for doc-review work-item filing (SA-0MYASQVO9009HJ5V).

``associate_work_item()`` used to issue an unconditional
``wl create --title "Release documentation review"``, so every doc-review run
minted another same-titled twin (SA-0MY0PA10G0066IQZ pinned the earlier
positional-title defect). It now files through the shared identity-aware
helper, identified per project/scope: a repeated run resolves the existing
item and appends an occurrence comment instead of creating a new one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from doc_review import DocReviewError, associate_work_item

REAL_WL = shutil.which("wl")
requires_wl = pytest.mark.skipif(
    REAL_WL is None,
    reason="requires the real wl CLI on PATH for the throwaway worklog store",
)


class _Proc:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _clean_env() -> dict[str, str]:
    """Environment scrubbed of worktree/session leakage for a fixture repo."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "IMPLEMENT_", "PI_", "WL_"))
    }
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _flag(argv: list[str], name: str) -> str | None:
    """Value following *name* in *argv*, or ``None``."""
    if name in argv:
        index = argv.index(name)
        if index + 1 < len(argv):
            return argv[index + 1]
    return None


def test_existing_work_item_is_returned_without_creating_one() -> None:
    def runner(argv):  # pragma: no cover - must not be called
        raise AssertionError("runner must not be called for an existing item")

    assert associate_work_item("SA-0EXISTING1", release=True, wl_runner=runner) == (
        "SA-0EXISTING1",
        False,
    )


def test_associate_work_item_files_via_shared_helper() -> None:
    """The filing must go through the identity-aware helper, not bare wl create."""
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[:2] == ["wl", "list"]:
            return _Proc(json.dumps({"success": True, "workItems": []}))
        if argv[:2] == ["wl", "create"]:
            return _Proc(
                json.dumps(
                    {
                        "success": True,
                        "outcome": "created",
                        "workItem": {"id": "SA-0CREATED1"},
                    }
                )
            )
        raise AssertionError(f"unexpected wl call: {argv}")

    work_item_id, created = associate_work_item(None, release=True, wl_runner=runner)

    assert (work_item_id, created) == ("SA-0CREATED1", True)
    creates = [c for c in calls if c[:2] == ["wl", "create"]]
    assert len(creates) == 1
    create = creates[0]
    # Title is passed via --title (never positionally) and stays the review title.
    assert create[2] == "--title"
    assert _flag(create, "--title") == "Release documentation review"
    assert _flag(create, "--issue-type") == "task"
    # The durable identity is what makes a repeated run resolve this item.
    assert _flag(create, "--finding-key") == "DOC-REVIEW-RELEASE:README.md"
    assert "Finding occurrence: DOC-REVIEW-RELEASE:README.md" in (
        _flag(create, "--occurrence-comment") or ""
    )


def test_non_release_and_scoped_runs_use_their_own_identities() -> None:
    seen: dict[str, str] = {}

    def runner(argv):
        if argv[:2] == ["wl", "list"]:
            return _Proc(json.dumps({"success": True, "workItems": []}))
        if argv[:2] == ["wl", "create"]:
            seen["title"] = _flag(argv, "--title") or ""
            seen["key"] = _flag(argv, "--finding-key") or ""
            return _Proc(
                json.dumps(
                    {"outcome": "created", "workItem": {"id": "SA-0CREATED2"}}
                )
            )
        raise AssertionError(f"unexpected wl call: {argv}")

    associate_work_item(None, release=False, wl_runner=runner)
    assert seen == {"title": "Documentation review", "key": "DOC-REVIEW:README.md"}

    associate_work_item(None, release=True, wl_runner=runner, scope="docs")
    assert seen == {
        "title": "Release documentation review",
        "key": "DOC-REVIEW-RELEASE:docs",
    }


def test_filing_failure_raises_doc_review_error() -> None:
    """A failed identity lookup fails closed: no item, a DocReviewError."""

    def runner(argv):
        if argv[:2] == ["wl", "list"]:
            return _Proc("", stderr="wl exploded", returncode=1)
        raise AssertionError(f"create must not be issued after a failed lookup: {argv}")

    with pytest.raises(DocReviewError):
        associate_work_item(None, release=True, wl_runner=runner)


@requires_wl
def test_repeat_run_creates_one_item_and_appends_occurrence_comment(
    tmp_path: Path,
) -> None:
    """Two consecutive runs for the same project/scope: one item, one comment."""
    root = tmp_path / "repo"
    root.mkdir()
    store = root / ".worklog"
    store.mkdir()
    init = subprocess.run(
        [
            REAL_WL,
            "init",
            "--worklog-dir",
            str(store),
            "--prefix",
            "DR",
            "--project-name",
            "doc review filing fixture",
            "--auto-export",
            "no",
            "--auto-sync",
            "no",
            "--agents-template",
            "skip",
            "--json",
        ],
        cwd=str(root),
        capture_output=True,
        text=True,
        env=_clean_env(),
        check=False,
    )
    assert init.returncode == 0, f"wl init failed: {init.stdout} {init.stderr}"

    def runner(argv):
        # Inject the throwaway store; the argv itself is production-built.
        return subprocess.run(
            [*argv, "--worklog-dir", str(store)],
            cwd=str(root),
            capture_output=True,
            text=True,
            env=_clean_env(),
            check=False,
        )

    first = associate_work_item(
        None, release=True, wl_runner=runner, repo_root=root
    )
    second = associate_work_item(
        None, release=True, wl_runner=runner, repo_root=root
    )

    assert first[1] is True, "the first run creates the review item"
    assert second == (first[0], False), "the second run reuses it, creating nothing"

    def wl(*args: str) -> dict:
        proc = subprocess.run(
            [REAL_WL, "--worklog-dir", str(store), *args, "--json"],
            cwd=str(root),
            capture_output=True,
            text=True,
            env=_clean_env(),
            check=False,
        )
        assert proc.returncode == 0, f"wl {args}\n{proc.stdout}\n{proc.stderr}"
        return json.loads(proc.stdout)

    items = wl("list", "--deleted").get("workItems", [])
    assert len(items) == 1, "a repeated run must create zero new items"
    assert items[0]["title"] == "Release documentation review"
    assert items[0].get("findingKey") == "DOC-REVIEW-RELEASE:README.md"
    comments = wl("comment", "list", first[0]).get("comments", [])
    occurrences = [
        c.get("comment", "")
        for c in comments
        if "Finding occurrence: DOC-REVIEW-RELEASE:README.md" in c.get("comment", "")
    ]
    assert occurrences, "the repeat run must append an occurrence comment"

    # A different scope is a different identity: its own review item.
    scoped = associate_work_item(
        None, release=True, wl_runner=runner, scope="docs", repo_root=root
    )
    assert scoped[0] != first[0]
    assert scoped[1] is True
    assert len(wl("list", "--deleted").get("workItems", [])) == 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__]))
