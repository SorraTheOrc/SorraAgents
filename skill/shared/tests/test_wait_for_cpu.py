"""Tests for the shared CPU-availability wait helper (SA-0MXIV59PR008683O).

The helper blocks until host CPU usage drops below a threshold (default 80%),
emitting a heartbeat line at least every 60 seconds while waiting, and fails
loudly when a generous, env-configurable bound (``TEST_CPU_WAIT_TIMEOUT``,
default 1800 s) expires. The CPU sampler, clock and sleep are injectable, so
every test here drives synthetic readings — no real sleeping and no real CPU
dependency (AC4).

Covers:
- AC1/AC4: the gate blocks while CPU >= threshold and proceeds once below,
  via an injectable sampler.
- AC2: heartbeat cadence (at least every 60 s) and the exact line form
  ``Waiting for CPU availability to run tests (x minutes)``.
- AC3: ``TEST_CPU_THRESHOLD`` / ``TEST_CPU_WAIT_TIMEOUT`` env overrides,
  mirroring the ``TEST_LOCK_TIMEOUT`` invalid-value fallback pattern.
- Bounded wait (constraint A2): expiry raises ``CpuWaitTimeout`` with a clear
  error naming both env vars.
- Fail-open: an unavailable/broken sampler never blocks a run.
- CLI exit codes: 0 proceeded, 1 timeout.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

import pytest

from shared.wait_for_cpu import (
    DEFAULT_CPU_THRESHOLD,
    DEFAULT_WAIT_TIMEOUT,
    HEARTBEAT_INTERVAL,
    THRESHOLD_ENV,
    WAIT_TIMEOUT_ENV,
    CpuWaitTimeout,
    resolve_cpu_threshold,
    resolve_cpu_wait_timeout,
    wait_for_cpu,
)

_HELPER = Path(__file__).resolve().parent.parent / "wait_for_cpu.py"

#: The exact heartbeat line form pinned by AC2.
_HEARTBEAT_RE = re.compile(
    r"^Waiting for CPU availability to run tests \((\d+) minutes\)$"
)


class FakeClock:
    """Deterministic monotonic clock advanced only by ``sleep``."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds > 0, "sleep must be positive (loop would spin)"
        self.now += seconds


def make_sampler(readings: list[float]):
    """A sampler returning *readings* in order; the last reading repeats."""
    state = {"calls": 0}

    def sampler() -> float:
        i = state["calls"]
        state["calls"] += 1
        return readings[min(i, len(readings) - 1)]

    sampler.calls = state
    return sampler


# ---------------------------------------------------------------------------
# AC1/AC4: blocking gate with an injectable sampler
# ---------------------------------------------------------------------------


def test_proceeds_immediately_when_cpu_below_threshold():
    """A first reading below the threshold returns without waiting or
    emitting any heartbeat."""
    clock = FakeClock()
    emitted: list[str] = []
    sampler = make_sampler([50.0])

    elapsed = wait_for_cpu(
        threshold=80.0,
        timeout=1800.0,
        sampler=sampler,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        emit=emitted.append,
    )

    assert elapsed == 0.0
    assert sampler.calls["calls"] == 1
    assert emitted == []
    assert clock.now == 1000.0  # no sleep happened


def test_blocks_until_cpu_drops_below_threshold():
    """High readings keep the gate blocked; the run proceeds as soon as a
    reading drops below the threshold."""
    clock = FakeClock()
    emitted: list[str] = []
    # 95, 95, then 40 — the third sample proceeds.
    sampler = make_sampler([95.0, 95.0, 40.0])

    elapsed = wait_for_cpu(
        threshold=80.0,
        timeout=1800.0,
        sampler=sampler,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        emit=emitted.append,
    )

    assert sampler.calls["calls"] == 3
    assert elapsed == pytest.approx(120.0)  # two 60 s sleeps
    assert clock.now == pytest.approx(1120.0)
    assert len(emitted) == 2  # heartbeats at 0 and 60 s


# ---------------------------------------------------------------------------
# AC2: heartbeat cadence and line form
# ---------------------------------------------------------------------------


def test_heartbeat_cadence_and_line_form():
    """While waiting, a heartbeat is emitted at least every 60 s in the exact
    form ``Waiting for CPU availability to run tests (x minutes)`` with the
    elapsed minute count."""
    assert HEARTBEAT_INTERVAL == 60.0
    clock = FakeClock()
    emitted: list[str] = []
    sampler = make_sampler([95.0])  # never drops

    with pytest.raises(CpuWaitTimeout):
        wait_for_cpu(
            threshold=80.0,
            timeout=300.0,
            sampler=sampler,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            emit=emitted.append,
        )

    assert len(emitted) == 5  # 0, 60, 120, 180, 240 s — then timeout at 300
    minutes = []
    for line in emitted:
        match = _HEARTBEAT_RE.match(line)
        assert match, f"heartbeat line malformed: {line!r}"
        minutes.append(int(match.group(1)))
    assert minutes == [0, 1, 2, 3, 4]


def test_heartbeat_interval_is_configurable():
    """A shorter heartbeat interval emits correspondingly more often (the
    test skill could tighten cadence for short waits)."""
    clock = FakeClock()
    emitted: list[str] = []
    sampler = make_sampler([95.0])

    with pytest.raises(CpuWaitTimeout):
        wait_for_cpu(
            threshold=80.0,
            timeout=100.0,
            sampler=sampler,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            heartbeat_interval=30.0,
            emit=emitted.append,
        )

    # Heartbeats at 0, 30, 60, 90 s; timeout raises at 100 s.
    assert len(emitted) == 4


# ---------------------------------------------------------------------------
# Bounded wait (constraint A2): expiry raises a clear error
# ---------------------------------------------------------------------------


def test_timeout_expiry_raises_with_clear_error():
    """An expired bound raises ``CpuWaitTimeout`` naming the threshold, the
    bound and both override env vars — never a silent hang."""
    clock = FakeClock()
    sampler = make_sampler([95.0])

    with pytest.raises(CpuWaitTimeout) as excinfo:
        wait_for_cpu(
            threshold=80.0,
            timeout=120.0,
            sampler=sampler,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            emit=lambda _line: None,
        )

    message = str(excinfo.value)
    assert "80" in message
    assert "120" in message
    assert THRESHOLD_ENV in message
    assert WAIT_TIMEOUT_ENV in message


def test_cpu_drop_at_the_deadline_still_proceeds():
    """The CPU check runs before the timeout check: a reading that drops
    below the threshold right at the deadline proceeds instead of raising."""
    clock = FakeClock()
    sampler = make_sampler([95.0, 40.0])  # second sample lands at t=60

    elapsed = wait_for_cpu(
        threshold=80.0,
        timeout=60.0,
        sampler=sampler,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        emit=lambda _line: None,
    )

    assert elapsed == pytest.approx(60.0)


def test_threshold_above_100_disables_the_gate():
    """A threshold above 100 is the explicit disable hatch: the wait returns
    immediately and never calls the sampler."""

    def exploding_sampler():  # pragma: no cover - must not be called
        raise AssertionError("sampler consulted with the gate disabled")

    emitted: list[str] = []
    elapsed = wait_for_cpu(
        threshold=101.0,
        timeout=1.0,
        sampler=exploding_sampler,
        sleep=lambda _s: (_ for _ in ()).throw(AssertionError("slept")),
        emit=emitted.append,
    )

    assert elapsed == 0.0
    assert emitted == []


# ---------------------------------------------------------------------------
# AC3: env-var overrides (TEST_LOCK_TIMEOUT pattern)
# ---------------------------------------------------------------------------


def test_env_overrides_take_precedence(monkeypatch):
    monkeypatch.setenv(THRESHOLD_ENV, "42")
    monkeypatch.setenv(WAIT_TIMEOUT_ENV, "60")
    assert resolve_cpu_threshold() == 42.0
    assert resolve_cpu_wait_timeout() == 60.0


def test_defaults_without_env(monkeypatch):
    monkeypatch.delenv(THRESHOLD_ENV, raising=False)
    monkeypatch.delenv(WAIT_TIMEOUT_ENV, raising=False)
    assert resolve_cpu_threshold() == DEFAULT_CPU_THRESHOLD == 80.0
    assert resolve_cpu_wait_timeout() == DEFAULT_WAIT_TIMEOUT == 1800.0


def test_invalid_env_values_fall_back_with_warning(monkeypatch, capsys):
    """An invalid value is ignored with a warning — a misconfigured
    environment can never break or silently disable the gate."""
    monkeypatch.setenv(THRESHOLD_ENV, "bogus")
    monkeypatch.setenv(WAIT_TIMEOUT_ENV, "bogus")
    assert resolve_cpu_threshold() == DEFAULT_CPU_THRESHOLD
    assert resolve_cpu_wait_timeout() == DEFAULT_WAIT_TIMEOUT
    captured = capsys.readouterr()
    assert THRESHOLD_ENV in captured.err
    assert WAIT_TIMEOUT_ENV in captured.err


# ---------------------------------------------------------------------------
# Fail-open: a broken sampler must never block a run
# ---------------------------------------------------------------------------


def test_broken_sampler_fails_open_once():
    """If CPU sampling is unavailable (e.g. psutil missing), the wait warns
    once and proceeds — the gate degrades to a no-op, never a block."""

    def broken():
        raise RuntimeError("psutil unavailable")

    clock = FakeClock()
    emitted: list[str] = []

    elapsed = wait_for_cpu(
        threshold=80.0,
        timeout=1800.0,
        sampler=broken,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        emit=emitted.append,
    )

    assert elapsed == 0.0
    assert len(emitted) == 1
    assert "sampling unavailable" in emitted[0].lower()


# ---------------------------------------------------------------------------
# CLI exit codes
# ---------------------------------------------------------------------------


def _run_cli(args, env=None, timeout=60):
    run_env = dict(os.environ)
    run_env.pop(THRESHOLD_ENV, None)
    run_env.pop(WAIT_TIMEOUT_ENV, None)
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, str(_HELPER), *args],
        capture_output=True,
        text=True,
        env=run_env,
        timeout=timeout,
    )


def test_cli_proceeds_when_threshold_satisfied():
    """A threshold no real host can exceed (101%) exits 0 immediately."""
    result = _run_cli(["--threshold", "101", "--timeout", "5"])
    assert result.returncode == 0, result.stderr


def test_cli_times_out_with_exit_1():
    """A threshold no reading can satisfy (0%) exits 1 at the bound."""
    result = _run_cli(["--threshold", "0", "--timeout", "1"])
    assert result.returncode == 1, result.stdout + result.stderr


def test_cli_reads_env_threshold():
    """``TEST_CPU_THRESHOLD`` supplies the threshold when no flag is given."""
    result = _run_cli(["--timeout", "5"], env={THRESHOLD_ENV: "101"})
    assert result.returncode == 0, result.stderr