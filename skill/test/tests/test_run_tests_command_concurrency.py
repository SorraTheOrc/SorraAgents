"""Concurrent command execution inside a full-scope suite (SA-0MXP8JG3R002HGQV).

The suite's resolved commands (pytest + the node suites) run concurrently
under the *existing* bounded test-slot semaphore/lane — no new concurrency
budget — and their results are aggregated in the resolved command order, so
the returned result is identical to the sequential path regardless of
completion order.

Covers:
- AC1: the commands run concurrently under the existing semaphore ceiling and
  the resolved command list / per-command results match the sequential path.
- AC2: aggregation is deterministic and order-independent (out-of-order
  completion still reports failures/stdout/timings in resolved order).
- AC3: exit code, failure parsing (pytest vs node), cache entries and notices
  match the sequential path for pass, single-command failure and timeout.
- AC4: the timeout budget is derived per command (waves under the ceiling),
  not from the sequential sum.
- AC5: per-command elapsed times are recorded in the result
  (``command_timings``).
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
_RUNNER_DIR = _SCRIPT_DIR.parent / "scripts"
if str(_RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNNER_DIR))
_REPO_ROOT = _SCRIPT_DIR.parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import run_tests
from run_tests import (
    NOTICE_COMMAND_NOT_FOUND,
    NOTICE_SUITE_TIMEOUT,
    TEST_MAX_CONCURRENCY_ENV,
    run_suite,
)

pytest.importorskip("shared.process_semaphore")

from shared.process_semaphore import ENV_LOCK_DIR

_PYTEST_CMD = "pytest -q -r a --disable-warnings tests/test_one.py"
#: Four resolved commands (the repo's pytest + three node suites). Each
#: command's last argv token (``_key``) is unique, so a fake runner can tell
#: them apart regardless of the pytest executable resolution.
_COMMANDS = [
    _PYTEST_CMD,
    'node --test "tests/node/**/*.mjs"',
    'node --test "tests/cli/**/*.mjs"',
    'node --test "tests/unit/**/*.mjs"',
]
_KEYS = [
    "tests/test_one.py",
    "tests/node/**/*.mjs",
    "tests/cli/**/*.mjs",
    "tests/unit/**/*.mjs",
]


@pytest.fixture(autouse=True)
def _isolated_pools(tmp_path, monkeypatch):
    """Isolate the host-wide semaphore namespaces for every test."""
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "locks"))
    for name in (
        TEST_MAX_CONCURRENCY_ENV,
        "TEST_MAX_CONCURRENCY_FAST",
        "TEST_LOCK_TIMEOUT",
        "TEST_LOCK_JITTER",
    ):
        monkeypatch.delenv(name, raising=False)


def _multi_command_repo(tmp_path: Path, commands: list[str]) -> Path:
    """A repo whose pinned ``suiteCommands`` are *commands*, in order."""
    repo = tmp_path / "repo"
    (repo / ".pi").mkdir(parents=True)
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps({"suiteCommands": commands}), encoding="utf-8"
    )
    return repo


def _proc(stdout: str = "ok", stderr: str = "", returncode: int = 0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def _key(cmd_list) -> str:
    return cmd_list[-1]


class TestConcurrentCommandExecution:
    """AC1: commands run concurrently under the existing semaphore ceiling."""

    def test_full_suite_commands_overlap_and_preserve_resolved_order(
        self, tmp_path
    ) -> None:
        repo = _multi_command_repo(tmp_path, _COMMANDS)
        lock = threading.Lock()
        active = 0
        max_active = 0
        seen: list[str] = []

        def fake_run(cmd_list, **kwargs):
            nonlocal active, max_active
            key = _key(cmd_list)
            with lock:
                active += 1
                max_active = max(max_active, active)
                seen.append(key)
            try:
                # Long enough that a sequential loop could never overlap:
                # every command is in flight at once when run concurrently.
                time.sleep(0.3)
            finally:
                with lock:
                    active -= 1
            return _proc(stdout=f"out:{key}")

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["success"] is True, result
        # All four commands overlapped — concurrency actually happened.
        assert max_active == len(_COMMANDS), (max_active, seen)
        assert sorted(seen) == sorted(_KEYS), seen
        # Resolved command list is identical (joined deterministic order).
        assert result["command"] == " && ".join(_COMMANDS)
        assert result["command_count"] == len(_COMMANDS)
        # Per-command output is aggregated in the resolved order, not the
        # (nondeterministic) completion order.
        positions = [result["stdout"].find(f"out:{key}") for key in _KEYS]
        assert all(pos >= 0 for pos in positions), result["stdout"]
        assert positions == sorted(positions), positions

    def test_commands_queue_on_the_existing_semaphore_ceiling(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "2")
        repo = _multi_command_repo(tmp_path, _COMMANDS)
        lock = threading.Lock()
        active = 0
        max_active = 0

        def fake_run(cmd_list, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.3)
            finally:
                with lock:
                    active -= 1
            return _proc()

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["success"] is True, result
        assert result["command_count"] == len(_COMMANDS)
        # The host-wide ceiling (2) remains the only concurrency budget: the
        # four commands ran in two waves, never all four at once.
        assert max_active == 2, max_active


class TestDeterministicAggregation:
    """AC2: aggregation is order-independent, reported in resolved order."""

    def test_out_of_order_completion_aggregates_in_resolved_order(
        self, tmp_path
    ) -> None:
        commands = [
            "pytest -q -r a tests/test_first.py",
            "pytest -q -r a tests/test_second.py",
            "pytest -q -r a tests/test_third.py",
        ]
        repo = _multi_command_repo(tmp_path, commands)
        # The FIRST command finishes LAST, so completion order is reversed.
        delays = {
            "tests/test_first.py": 0.4,
            "tests/test_second.py": 0.2,
            "tests/test_third.py": 0.0,
        }
        names = {
            "tests/test_first.py": "test_first",
            "tests/test_second.py": "test_second",
            "tests/test_third.py": "test_third",
        }

        def fake_run(cmd_list, **kwargs):
            key = _key(cmd_list)
            time.sleep(delays[key])
            name = names[key]
            marked = f"marker-{name}"
            return _proc(
                stdout=(
                    f"FAILED {key}::{name} - AssertionError\n{marked}"
                ),
                returncode=1,
            )

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["success"] is False
        assert [f["test_name"] for f in result["failures"]] == [
            "tests/test_first.py::test_first",
            "tests/test_second.py::test_second",
            "tests/test_third.py::test_third",
        ], result["failures"]
        # stdout is concatenated in resolved order too.
        markers = [
            result["stdout"].find(f"marker-test_{name}")
            for name in ("first", "second", "third")
        ]
        assert all(m >= 0 for m in markers), result["stdout"]
        assert markers == sorted(markers), markers
        # Per-command timings are also in resolved order.
        assert [t["command"] for t in result["command_timings"]] == commands


class TestSequentialEquivalence:
    """AC3: pass, failure, timeout, cache and notices match sequential."""

    def test_pass_result_is_green(self, tmp_path) -> None:
        repo = _multi_command_repo(tmp_path, _COMMANDS)
        with mock.patch.object(
            run_tests, "_run_cmd", return_value=_proc("all good")
        ):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["success"] is True
        assert result["returncode"] == 0
        assert result["exit_code"] == 0
        assert result["failures"] == []
        assert result["notice"] == ""
        assert result["notice_code"] == ""

    def test_single_command_failure_parsed_per_command_parser(self, tmp_path) -> None:
        commands = [
            "pytest -q -r a tests/test_broken.py",
            'node --test "tests/node/**/*.mjs"',
        ]
        repo = _multi_command_repo(tmp_path, commands)

        def fake_run(cmd_list, **kwargs):
            if _key(cmd_list) == "tests/test_broken.py":
                return _proc(
                    stdout="FAILED tests/test_broken.py::test_boom - AssertionError",
                    returncode=1,
                )
            return _proc(
                stdout="not ok 1 - node broken test\n  error: |- \n    boom\n  ...",
                returncode=2,
            )

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["success"] is False
        names = [f["test_name"] for f in result["failures"]]
        assert names == ["tests/test_broken.py::test_boom", "node broken test"], names
        # The last non-zero exit in resolved order is the aggregate code.
        assert result["exit_code"] == 2
        assert result["returncode"] == 2

    def test_earlier_failure_exit_code_survives_a_later_pass(self, tmp_path) -> None:
        commands = [
            "pytest -q -r a tests/test_broken.py",
            'node --test "tests/node/**/*.mjs"',
        ]
        repo = _multi_command_repo(tmp_path, commands)

        def fake_run(cmd_list, **kwargs):
            if _key(cmd_list) == "tests/test_broken.py":
                return _proc(
                    stdout="FAILED tests/test_broken.py::test_boom - AssertionError",
                    returncode=3,
                )
            return _proc(stdout="ok", returncode=0)

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["success"] is False
        assert result["exit_code"] == 3
        assert [f["test_name"] for f in result["failures"]] == [
            "tests/test_broken.py::test_boom"
        ]

    def test_timeout_reports_timeout_notice_and_no_failures(self, tmp_path) -> None:
        commands = [
            "pytest -q -r a tests/test_broken.py",
            'node --test "tests/node/**/*.mjs"',
        ]
        repo = _multi_command_repo(tmp_path, commands)

        def fake_run(cmd_list, **kwargs):
            if _key(cmd_list) == "tests/test_broken.py":
                return _proc(
                    stdout="FAILED tests/test_broken.py::test_boom - AssertionError",
                    returncode=1,
                )
            raise subprocess.TimeoutExpired(cmd_list, timeout=60)

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        # Sequential early-return semantics: the timeout verdict wins and
        # carries no parsed failures, even though another command failed.
        assert result["success"] is False
        assert result["notice_code"] == NOTICE_SUITE_TIMEOUT
        assert "suite timed out" in result["notice"]
        assert result["failures"] == []
        assert result["exit_code"] is None

    def test_command_not_found_reports_notice(self, tmp_path) -> None:
        repo = _multi_command_repo(tmp_path, _COMMANDS)

        def fake_run(cmd_list, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "vitest")

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        assert result["notice_code"] == NOTICE_COMMAND_NOT_FOUND
        assert "vitest" in result["notice"]
        assert result["success"] is False
        assert result["failures"] == []

    def test_cache_entries_and_cached_flag_aggregate_in_resolved_order(
        self, tmp_path
    ) -> None:
        commands = [
            "pytest -q -r a tests/test_a.py",
            'node --test "tests/node/**/*.mjs"',
        ]
        repo = _multi_command_repo(tmp_path, commands)
        timestamps = {
            "tests/test_a.py": 10.0,
            "tests/node/**/*.mjs": 20.0,
        }

        def fake_cached(cmd, **kwargs):
            return {
                "command": cmd,
                "stdout": "cached",
                "stderr": "",
                "exit_code": 0,
                "cached": True,
                "completed_at": timestamps[cmd.split()[-1].strip('"')],
                "git_state": "tree-abc",
                "scope": "full",
                "fingerprint_kind": "tree",
                "interpreter": "",
            }

        with mock.patch.object(run_tests, "run_cached", side_effect=fake_cached):
            result = run_suite(
                "all",
                cwd=repo,
                use_cache=True,
                scope="full",
                fingerprint="tree-abc",
                timeout=60,
            )

        assert result["success"] is True
        assert result["cached"] is True
        assert [e["completed_at"] for e in result["cache_entries"]] == [10.0, 20.0]

    def test_cached_flag_false_when_any_command_misses_cache(self, tmp_path) -> None:
        commands = [
            "pytest -q -r a tests/test_a.py",
            'node --test "tests/node/**/*.mjs"',
        ]
        repo = _multi_command_repo(tmp_path, commands)

        def fake_cached(cmd, **kwargs):
            is_hit = cmd.endswith("tests/test_a.py")
            return {
                "command": cmd,
                "stdout": "ok",
                "stderr": "",
                "exit_code": 0,
                "cached": is_hit,
                "completed_at": 5.0,
                "git_state": "tree-abc",
                "scope": "full",
                "fingerprint_kind": "tree",
                "interpreter": "",
            }

        with mock.patch.object(run_tests, "run_cached", side_effect=fake_cached):
            result = run_suite("all", cwd=repo, use_cache=True, timeout=60)

        assert result["success"] is True
        assert result["cached"] is False
        assert len(result["cache_entries"]) == 1


class TestTimeoutBudget:
    """AC4: the timeout budget is per command (waves), not the sequential sum."""

    def test_total_timeout_is_per_command_wave_not_sequential_sum(
        self, tmp_path, monkeypatch
    ) -> None:
        repo = _multi_command_repo(tmp_path, _COMMANDS)
        monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "6")

        with mock.patch.object(run_tests, "_run_cmd", return_value=_proc()):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=90)

        assert result["command_count"] == 4
        assert result["configured_timeout"] == 90
        # Four commands under a ceiling of six fit in one wave: the worst-case
        # budget is one per-command timeout (90), never the sequential sum
        # (360).
        assert result["total_timeout_seconds"] == 90, result

    def test_total_timeout_scales_with_waves_under_a_smaller_ceiling(
        self, tmp_path, monkeypatch
    ) -> None:
        repo = _multi_command_repo(tmp_path, _COMMANDS)
        monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "2")

        with mock.patch.object(run_tests, "_run_cmd", return_value=_proc()):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=90)

        assert result["configured_timeout"] == 90
        # Four commands / ceiling 2 = two waves -> 2 x 90 = 180.
        assert result["total_timeout_seconds"] == 180, result


class TestCommandTimings:
    """AC5: per-command elapsed times are recorded in the result."""

    def test_command_timings_record_elapsed_and_wait_per_command(
        self, tmp_path
    ) -> None:
        commands = [
            "pytest -q -r a tests/test_one.py",
            'node --test "tests/node/**/*.mjs"',
            'node --test "tests/cli/**/*.mjs"',
        ]
        repo = _multi_command_repo(tmp_path, commands)
        delays = {
            "tests/test_one.py": 0.3,
            "tests/node/**/*.mjs": 0.05,
            "tests/cli/**/*.mjs": 0.0,
        }

        def fake_run(cmd_list, **kwargs):
            time.sleep(delays[_key(cmd_list)])
            return _proc()

        with mock.patch.object(run_tests, "_run_cmd", side_effect=fake_run):
            result = run_suite("all", cwd=repo, use_cache=False, timeout=60)

        timings = result["command_timings"]
        assert [t["command"] for t in timings] == commands
        assert all(t["cached"] is False for t in timings)
        assert all(t["slot_wait_seconds"] >= 0 for t in timings)
        assert timings[0]["elapsed_seconds"] >= 0.25, timings
        assert timings[1]["elapsed_seconds"] >= 0.03, timings
        assert isinstance(timings[2]["elapsed_seconds"], float), timings
        # Aggregate elapsed is still the sum of measured command executions,
        # unchanged by concurrency.
        assert result["elapsed_seconds"] == pytest.approx(
            sum(t["elapsed_seconds"] for t in timings), abs=0.05
        )
