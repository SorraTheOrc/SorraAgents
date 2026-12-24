"""Regression tests for the doc-review release work-item creation argv.

SA-0MY0PA10G0066IQZ: ``associate_work_item()`` used to build
``wl create "<title>" ...`` — a **positional** title. The real ``wl`` CLI
takes no positional title (only ``-t/--title``), so the documentation gate's
editing pass failed with

    wl create failed: error: required option '-t, --title <title>' not specified

and exited 15 whenever it had to create its release-scoped work item. These
tests pin the argv shape *and* exercise the real ``wl`` CLI parsing so a
regression to the positional form is caught, not just asserted.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from doc_review import associate_work_item


class _Proc:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def test_associate_work_item_passes_the_title_as_a_flag() -> None:
    """The argv must use ``--title <title>``, never a positional title."""
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        return _Proc(json.dumps({"workItem": {"id": "SA-0CREATED1"}}))

    work_item_id, created = associate_work_item(
        None, release=True, wl_runner=runner
    )

    assert (work_item_id, created) == ("SA-0CREATED1", True)
    assert calls == [
        [
            "wl",
            "create",
            "--title",
            "Release documentation review",
            "--issue-type",
            "task",
            "--json",
        ]
    ]

    calls.clear()
    associate_work_item(None, release=False, wl_runner=runner)
    assert calls[0][calls[0].index("--title") + 1] == "Documentation review"
    # No positional title: --title must immediately follow "create".
    assert calls[0][calls[0].index("create") + 1] == "--title"


def test_existing_work_item_is_returned_without_creating_one() -> None:
    def runner(argv):  # pragma: no cover - must not be called
        raise AssertionError("runner must not be called for an existing item")

    assert associate_work_item("SA-0EXISTING1", release=True, wl_runner=runner) == (
        "SA-0EXISTING1",
        False,
    )


@pytest.mark.skipif(shutil.which("wl") is None, reason="wl CLI not installed")
def test_real_wl_cli_accepts_the_creation_argv(tmp_path: Path) -> None:
    """End-to-end: the argv built above must be accepted by the real ``wl``.

    A fake runner cannot catch a required-option error (that is exactly the
    defect), so this drives the installed ``wl`` binary against a throw-away
    worklog store.
    """
    store = tmp_path / ".worklog"
    init = subprocess.run(
        [
            "wl", "init",
            "--worklog-dir", str(store),
            "--project-name", "DOC-REVIEW-ARGV",
            "--prefix", "DR",
            "--auto-export", "no",
            "--auto-sync", "no",
            "--json",
        ],
        input="\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert init.returncode == 0, f"wl init failed: {init.stdout} {init.stderr}"

    calls: list[list[str]] = []

    def runner(argv):
        # Inject the store location; the argv itself is what is under test.
        calls.append(list(argv))
        return subprocess.run(
            [*argv, "--worklog-dir", str(store)],
            capture_output=True,
            text=True,
            check=False,
        )

    work_item_id, created = associate_work_item(None, release=True, wl_runner=runner)

    assert created is True
    assert work_item_id, "the real CLI must return a created work-item id"
    show = subprocess.run(
        ["wl", "show", "--worklog-dir", str(store), work_item_id, "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert show.returncode == 0, f"wl show failed: {show.stdout} {show.stderr}"
    item = json.loads(show.stdout)["workItem"]
    assert item["title"] == "Release documentation review"
    assert item["issueType"] == "task"