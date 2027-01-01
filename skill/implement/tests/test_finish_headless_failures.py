"""Headless (non-TTY / stdin-EOF) finish failure policy.

Covers parent AC 2 (SA-0MXWIFNKI009T7OP): with stdin at EOF/non-TTY the finish
test loop must never abort through the interactive ``input()`` prompt. It
applies a structured, bounded recovery policy instead:

* **Transient infrastructure failures are retried automatically, within a
  small bound.** A gate failure classified by ``_gate_failure_kind`` as
  ``slot_contention``, ``killed``, ``timeout`` or ``infrastructure`` (the
  ``state_changed_during_run`` case) triggers a bounded retry count and then
  fails with a structured report — never an interactive abort.
* **Genuine failures exit immediately.** ``test_failure`` and ``unparsed``
  return after the first attempt with a structured report and zero automatic
  retries.
* **Classification reuses the single seam.** The retry/exit decision consults
  ``_gate_failure_kind`` — no second taxonomy is introduced — and no
  load-based delay or slot-pool capacity blocking is added (retry budget
  only).
* **Interactive TTY sessions keep the prompt.** A TTY stdin still gets the
  ``[Enter/skip/abort]`` prompt and its answers (e.g. ``abort``) are honoured.

Pinned contract for the implementation child (SA-0MY305MSW006BVL7)
------------------------------------------------------------------
Red-first tests, authored before the behaviour lands. Tests marked
``@pytest.mark.xfail(strict=True)`` pin the desired contract today: remove the
markers when the headless handler lands — a strict XPASS is the designed
reminder, because the suite must never stay green by accident.

Hermetic by construction: a temp git repository (``git_sandbox``) plus the
shared stubbed-finish-boundaries harness from ``test_finish_gate_commit_tree``
— no real worklog, no real main checkout, no network. The gate suite itself is
stubbed so each attempt's classified result is fully controlled.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement
from skill.implement.tests.test_finish_gate_commit_tree import (
    _stubbed_finish_boundaries,
)


# ---------------------------------------------------------------------------
# Synthetic gate results and hermetic fixtures
# ---------------------------------------------------------------------------


def _gate_result(**overrides) -> dict:
    """A minimal gate result dict shaped like ``_finalize_test_result`` output."""
    base = {
        "success": False,
        "failures": [],
        "notices": [],
        "notice_codes": [],
        "exit_code": 1,
        "skipped": False,
        "tooling": "suite",
        "scope": "full",
        "tree": None,
        "git_fingerprint": None,
        "composed_engine": None,
        "cached": False,
    }
    base.update(overrides)
    return base


def _build_clean_repo(tmp_path: Path) -> Path:
    """A hermetic, clean, committed repo the finish harness can point at."""
    repo = gs.init_repo(tmp_path / "headless-repo", default_branch="dev")
    (repo / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n.worklog/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("# Headless finish fixture\n", encoding="utf-8")
    gs.commit_all(repo, "seed headless finish fixture")
    return repo


def _head_tree(repo: Path) -> str:
    """The tree SHA the clean committed worktree stages — ``HEAD^{tree}``."""
    return gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()


class _FakeStdin:
    """Stand-in for ``sys.stdin`` with a controllable TTY/EOF character."""

    def __init__(self, *, is_tty: bool) -> None:
        self._is_tty = is_tty

    def isatty(self) -> bool:
        return self._is_tty

    def read(self, *args, **kwargs) -> str:  # noqa: ANN002 - file protocol
        return ""

    def readline(self, *args, **kwargs) -> str:  # noqa: ANN002 - file protocol
        return ""

    def fileno(self) -> int:
        raise OSError("fake stdin has no file descriptor")

    def close(self) -> None:  # pragma: no cover - protocol completeness
        return None


def _drive_finish(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
    results: list[dict],
    *,
    stdin_is_tty: bool,
    json_output: bool = False,
    input_response: str | None = None,
    failure_kind=None,
) -> dict:
    """Drive ``phase_finish`` with a scripted gate result sequence.

    *results* is consumed by attempt index; the final entry repeats if the
    finish loop asks for more attempts than supplied (so a bounded-retry test
    proves the loop stops on its own bound, not on exhausted fixtures).

    ``sys.stdin`` is a :class:`_FakeStdin` (non-TTY unless *stdin_is_tty*),
    and ``builtins.input`` is stubbed: with no *input_response* it raises
    ``EOFError`` like a headless stdin at EOF, while recording the call so the
    interactive-path test can assert the prompt really happened.
    """
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)
    calls = {"gate_suite": 0, "input": 0}
    tree = _head_tree(repo)

    def _gate_suite(cwd, scope="changed", base_ref=None):
        index = min(calls["gate_suite"], len(results) - 1)
        calls["gate_suite"] += 1
        result = copy.deepcopy(results[index])
        return result, {
            "available": True,
            "tree": tree,
            "staged_paths": [],
            "composed_engine": None,
        }

    def _input(prompt=""):
        calls["input"] += 1
        if input_response is not None:
            return input_response
        raise EOFError

    with _stubbed_finish_boundaries(repo, tmp_path):
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(implement, "run_gate_suite", side_effect=_gate_suite)
            )
            stack.enter_context(
                patch.object(sys, "stdin", _FakeStdin(is_tty=stdin_is_tty))
            )
            stack.enter_context(patch("builtins.input", side_effect=_input))
            if failure_kind is not None:
                stack.enter_context(
                    patch.object(
                        implement, "_gate_failure_kind", side_effect=failure_kind
                    )
                )
            report = implement.phase_finish(
                "SA-TEST", json_output=json_output, no_refactor=True
            )
    return {"report": report, "calls": calls}


def _assert_structured_headless_failure(
    report: dict, expected_reason: str, expected_attempt: int
) -> None:
    """The report is a structured finish failure, never an interactive abort."""
    assert report["success"] is False, report
    assert "Aborted by user" not in str(report.get("message", "")), report
    test_phase = report.get("test_phase")
    assert isinstance(test_phase, dict), (
        "headless failure must carry the structured test_phase classification: "
        f"{report}"
    )
    assert test_phase.get("reason") == expected_reason, test_phase
    assert test_phase.get("attempt") == expected_attempt, test_phase
    payload = json.loads(implement.format_json_output(report))
    assert payload["success"] is False, payload
    assert payload["test_phase"]["reason"] == expected_reason, payload


#: The transient infrastructure kinds the headless loop may retry, mapped to a
#: gate result that ``_gate_failure_kind`` classifies as that kind.
_TRANSIENT_CASES = [
    pytest.param(
        _gate_result(notice_codes=["slot_busy"], exit_code=1),
        implement.GATE_FAILURE_SLOT_CONTENTION,
        id="slot_contention",
    ),
    pytest.param(
        _gate_result(notice_codes=["killed"], exit_code=-9),
        implement.GATE_FAILURE_KILLED,
        id="killed",
    ),
    pytest.param(
        _gate_result(notice_codes=["suite_timeout"], exit_code=124),
        implement.GATE_FAILURE_TIMEOUT,
        id="timeout",
    ),
    pytest.param(
        _gate_result(
            state_changed_during_run=[
                {
                    "checkout": "worktree",
                    "before_commit": "a" * 40,
                    "after_commit": "b" * 40,
                }
            ],
            exit_code=1,
        ),
        implement.GATE_FAILURE_INFRASTRUCTURE,
        id="state_changed",
    ),
]


# ---------------------------------------------------------------------------
# AC2 — transient infrastructure failures retry automatically, bounded
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305MSW006BVL7: headless transient infrastructure failures abort "
        "at the EOF prompt instead of retrying within a bounded budget"
    ),
)
@pytest.mark.parametrize("result, expected_kind", _TRANSIENT_CASES)
def test_headless_transient_infrastructure_retries_bounded(
    tmp_path, monkeypatch, result, expected_kind
):
    """A transient infra failure retries automatically, up to a small bound.

    The classification comes from the existing ``_gate_failure_kind`` seam, and
    the loop stops at a small bound instead of running forever or aborting on
    the first attempt.
    """
    repo = _build_clean_repo(tmp_path)
    assert implement._gate_failure_kind(result) == expected_kind

    driven = _drive_finish(
        repo, tmp_path, monkeypatch, [result], stdin_is_tty=False
    )
    report = driven["report"]
    attempts = driven["calls"]["gate_suite"]

    assert report["success"] is False, report
    assert attempts >= 2, (
        "a transient infrastructure failure was not retried automatically: "
        f"{attempts} attempt(s)"
    )
    assert attempts <= implement.DEFAULT_MAX_RETRY + 1, (
        f"automatic retry budget is not small/bounded: {attempts} attempts"
    )
    assert len(report["steps"]["tests"]) == attempts, report["steps"]["tests"]
    _assert_structured_headless_failure(report, expected_kind, attempts)


# ---------------------------------------------------------------------------
# AC2 — test_failure / unparsed exit immediately with a structured report
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305MSW006BVL7: headless test_failure aborts at the EOF prompt "
        "instead of returning an immediate structured report"
    ),
)
def test_headless_test_failure_exits_immediately_with_structured_report(
    tmp_path, monkeypatch
):
    """A genuine test failure returns at once — zero automatic retries."""
    repo = _build_clean_repo(tmp_path)
    result = _gate_result(
        failures=["tests/test_red.py::test_boom"], exit_code=1
    )
    assert implement._gate_failure_kind(result) == implement.GATE_FAILURE_TESTS

    driven = _drive_finish(
        repo, tmp_path, monkeypatch, [result], stdin_is_tty=False
    )
    report = driven["report"]

    assert driven["calls"]["gate_suite"] == 1, (
        "a genuine test failure was retried automatically: "
        f"{driven['calls']['gate_suite']} attempts"
    )
    _assert_structured_headless_failure(
        report, implement.GATE_FAILURE_TESTS, expected_attempt=1
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305MSW006BVL7: headless unparsed gate result aborts at the EOF "
        "prompt instead of returning an immediate structured report"
    ),
)
def test_headless_unparsed_failure_exits_immediately_with_structured_report(
    tmp_path, monkeypatch
):
    """An unparsed gate failure returns at once — zero automatic retries."""
    repo = _build_clean_repo(tmp_path)
    result = _gate_result(notice_codes=["unparsed_failure"], exit_code=1)
    assert implement._gate_failure_kind(result) == implement.GATE_FAILURE_UNPARSED

    driven = _drive_finish(
        repo, tmp_path, monkeypatch, [result], stdin_is_tty=False
    )
    report = driven["report"]

    assert driven["calls"]["gate_suite"] == 1, (
        "an unparsed failure was retried automatically: "
        f"{driven['calls']['gate_suite']} attempts"
    )
    _assert_structured_headless_failure(
        report, implement.GATE_FAILURE_UNPARSED, expected_attempt=1
    )


# ---------------------------------------------------------------------------
# AC2 — classification reuses ``_gate_failure_kind`` (no second taxonomy)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305MSW006BVL7: headless retry policy does not yet exist to "
        "consult the _gate_failure_kind seam"
    ),
)
def test_headless_retry_decision_consults_gate_failure_kind(tmp_path, monkeypatch):
    """The seam's classification drives the retry decision.

    The raw result looks like slot contention, but ``_gate_failure_kind`` says
    ``test_failure`` — a second taxonomy inspecting notices would retry it.
    Going through the seam means the immediate-exit decision wins.
    """
    repo = _build_clean_repo(tmp_path)
    raw = _gate_result(notice_codes=["slot_busy"], exit_code=1)

    driven = _drive_finish(
        repo,
        tmp_path,
        monkeypatch,
        [raw],
        stdin_is_tty=False,
        failure_kind=lambda _result: implement.GATE_FAILURE_TESTS,
    )
    report = driven["report"]

    assert driven["calls"]["gate_suite"] == 1, (
        "the retry decision bypassed _gate_failure_kind and reclassified the "
        f"raw result: {driven['calls']['gate_suite']} attempts"
    )
    _assert_structured_headless_failure(
        report, implement.GATE_FAILURE_TESTS, expected_attempt=1
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305MSW006BVL7: headless retry policy does not yet exist to "
        "consult the _gate_failure_kind seam"
    ),
)
def test_headless_retry_follows_gate_failure_kind_over_raw_failure_shape(
    tmp_path, monkeypatch
):
    """Conversely, a seam classification of a transient kind triggers retries.

    The raw result carries structured failures (which a parallel classifier
    would call ``test_failure``), but ``_gate_failure_kind`` returns
    ``slot_contention`` — proving the seam, not the raw shape, decides.
    """
    repo = _build_clean_repo(tmp_path)
    raw = _gate_result(failures=["tests/test_red.py::test_boom"], exit_code=1)

    driven = _drive_finish(
        repo,
        tmp_path,
        monkeypatch,
        [raw],
        stdin_is_tty=False,
        failure_kind=lambda _result: implement.GATE_FAILURE_SLOT_CONTENTION,
    )
    report = driven["report"]

    assert driven["calls"]["gate_suite"] >= 2, (
        "the retry decision ignored the _gate_failure_kind classification: "
        f"{driven['calls']['gate_suite']} attempt(s)"
    )
    assert report["success"] is False, report
    _assert_structured_headless_failure(
        report,
        implement.GATE_FAILURE_SLOT_CONTENTION,
        expected_attempt=driven["calls"]["gate_suite"],
    )


# ---------------------------------------------------------------------------
# AC2 — retry budget only: no load-based delay, no slot-pool capacity blocking
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305MSW006BVL7: headless retry policy does not yet exist; its "
        "no-sleep / no-load-gating behaviour cannot be observed"
    ),
)
def test_headless_retries_add_no_sleep_or_load_based_blocking(
    tmp_path, monkeypatch
):
    """Retries run on the retry budget alone — no sleeps, no load gate.

    High host load must not block the retry, and the loop must not sleep
    between attempts.
    """
    repo = _build_clean_repo(tmp_path)
    slot_busy = _gate_result(notice_codes=["slot_busy"], exit_code=1)
    sleeps: list[float] = []

    def _record_sleep(seconds):
        sleeps.append(seconds)

    with patch.object(
        implement.os, "getloadavg", return_value=(999.0, 999.0, 999.0)
    ), patch.object(time, "sleep", side_effect=_record_sleep):
        driven = _drive_finish(
            repo, tmp_path, monkeypatch, [slot_busy], stdin_is_tty=False
        )
    report = driven["report"]
    attempts = driven["calls"]["gate_suite"]

    assert attempts >= 2, (
        "a transient infrastructure failure was not retried under high load: "
        f"{attempts} attempt(s)"
    )
    assert attempts <= implement.DEFAULT_MAX_RETRY + 1, attempts
    assert sleeps == [], f"retry loop slept between attempts: {sleeps}"
    assert report["success"] is False, report


# ---------------------------------------------------------------------------
# AC2 — interactive TTY prompt path is preserved
# ---------------------------------------------------------------------------


def test_interactive_tty_prompt_is_preserved(tmp_path, monkeypatch):
    """A TTY stdin still prompts, and ``abort`` is still honoured."""
    repo = _build_clean_repo(tmp_path)
    result = _gate_result(failures=["tests/test_red.py::test_boom"], exit_code=1)

    driven = _drive_finish(
        repo,
        tmp_path,
        monkeypatch,
        [result],
        stdin_is_tty=True,
        input_response="abort",
    )
    report = driven["report"]

    assert driven["calls"]["input"] >= 1, (
        "the interactive prompt was removed for a TTY session"
    )
    assert report["success"] is False, report
    assert "Aborted by user" in str(report.get("message", "")), report
    assert driven["calls"]["gate_suite"] == 1, (
        "an interactive session with 'abort' must not auto-retry: "
        f"{driven['calls']['gate_suite']} attempts"
    )
