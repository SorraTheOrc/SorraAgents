#!/usr/bin/env python3
"""Block until host CPU usage drops below a threshold, with a heartbeat.

(SA-0MXIV59PR008683O) Concurrent agents frequently saturate the host by
launching test suites simultaneously. This helper is the shared *precondition*
the test runner checks before acquiring a concurrency slot: while host CPU
usage is at or above the threshold (default 80%) it waits — emitting a
heartbeat line at least every 60 seconds in the form
``Waiting for CPU availability to run tests (x minutes)`` — and proceeds the
moment usage drops below the threshold.

The wait is **bounded** (``TEST_CPU_WAIT_TIMEOUT``, default 1800 s): a
permanently-busy host must not park an agent forever, so expiry raises
:class:`CpuWaitTimeout` with a clear error naming both override env vars —
consistent with the ``TEST_LOCK_TIMEOUT`` bounded-wait philosophy.

The CPU sampler, clock and sleep are **injectable** (AC4): tests drive
synthetic readings with no real sleeping or CPU dependency. The default
sampler measures host CPU with ``psutil.cpu_percent`` over a short window
(risk mitigation for threshold flicker, SA-0MXIV59PR008683O); a sampler that
fails (e.g. psutil missing) **fails open** — the gate warns once and proceeds,
never blocking a run on a broken measurement.

Usage (CLI)::

    wait_for_cpu.py                          # defaults from env vars
    wait_for_cpu.py --threshold 70 --timeout 600
    TEST_CPU_THRESHOLD=60 wait_for_cpu.py

Exit codes: 0 CPU available (proceeded), 1 timeout, 2 usage error.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Callable

#: Default CPU-usage threshold (percent): proceed below, wait at or above.
DEFAULT_CPU_THRESHOLD = 80.0
#: Default bounded wait (seconds) before :class:`CpuWaitTimeout` (constraint
#: A2 — a permanently-busy host must not park an agent forever).
DEFAULT_WAIT_TIMEOUT = 1800.0
#: Heartbeat cadence (seconds) — a progress line is emitted at least this
#: often while waiting (AC2, mirroring wait_for_job.py's convention).
HEARTBEAT_INTERVAL = 60.0
#: Short psutil sampling window (seconds) — long enough to be meaningful,
#: short enough not to add noticeable latency to a gate check (risk:
#: threshold flicker mitigation, SA-0MXIV59PR008683O).
DEFAULT_SAMPLE_INTERVAL = 1.0

#: Env vars overriding the threshold and the bounded wait (AC3), mirroring
#: the ``TEST_LOCK_TIMEOUT`` override pattern.
THRESHOLD_ENV = "TEST_CPU_THRESHOLD"
WAIT_TIMEOUT_ENV = "TEST_CPU_WAIT_TIMEOUT"

#: Heartbeat line template (AC2 pins the rendered form).
DEFAULT_MESSAGE = "Waiting for CPU availability to run tests ({minutes} minutes)"

#: CLI exit codes.
EXIT_PROCEEDED = 0
EXIT_TIMEOUT = 1
EXIT_USAGE = 2


class CpuWaitTimeout(RuntimeError):
    """Raised when CPU usage stays at or above the threshold past the bound.

    The message names the threshold, the bound and both override env vars so
    an operator (or an agent reading a failure notice) can act on it without
    decoding the internals.
    """


def _warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def resolve_cpu_threshold(env: dict | None = None) -> float:
    """Resolve the CPU threshold: ``TEST_CPU_THRESHOLD`` env var > default.

    An invalid (non-numeric) value is ignored with a warning so a
    misconfigured environment can never break or silently disable the gate
    (the ``TEST_LOCK_TIMEOUT`` invalid-value pattern).
    """
    env = os.environ if env is None else env
    raw = env.get(THRESHOLD_ENV)
    if raw:
        try:
            return float(raw)
        except ValueError:
            _warn(
                f"invalid {THRESHOLD_ENV} value {raw!r}; "
                f"using default {DEFAULT_CPU_THRESHOLD}"
            )
    return DEFAULT_CPU_THRESHOLD


def resolve_cpu_wait_timeout(env: dict | None = None) -> float:
    """Resolve the bounded wait: ``TEST_CPU_WAIT_TIMEOUT`` env var > default.

    Same invalid-value fallback as :func:`resolve_cpu_threshold`.
    """
    env = os.environ if env is None else env
    raw = env.get(WAIT_TIMEOUT_ENV)
    if raw:
        try:
            return float(raw)
        except ValueError:
            _warn(
                f"invalid {WAIT_TIMEOUT_ENV} value {raw!r}; "
                f"using default {DEFAULT_WAIT_TIMEOUT}"
            )
    return DEFAULT_WAIT_TIMEOUT


def make_psutil_sampler(sample_interval: float = DEFAULT_SAMPLE_INTERVAL):
    """Return a zero-argument sampler measuring host CPU percent.

    Each call blocks for *sample_interval* seconds and returns the average
    CPU usage over that window (``psutil.cpu_percent(interval=...)``) — a
    short window keeps the check responsive while filtering instant flicker.
    Raises ``ImportError`` when psutil is unavailable; callers fail open.
    """
    import psutil  # local import: the helper degrades without psutil

    def sampler() -> float:
        return float(psutil.cpu_percent(interval=sample_interval))

    return sampler


def wait_for_cpu(
    threshold: float = DEFAULT_CPU_THRESHOLD,
    timeout: float = DEFAULT_WAIT_TIMEOUT,
    *,
    sampler: Callable[[], float] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    heartbeat_interval: float = HEARTBEAT_INTERVAL,
    sample_interval: float = DEFAULT_SAMPLE_INTERVAL,
    emit: Callable[[str], None] = print,
    message: str = DEFAULT_MESSAGE,
) -> float:
    """Wait until host CPU usage drops below *threshold*; return the wait.

    Blocks while the sampled CPU usage is at or above *threshold*, emitting a
    heartbeat (via *emit*) at least every *heartbeat_interval* seconds in the
    ``message`` template's ``{minutes}`` form, and proceeds as soon as a
    reading drops below *threshold* — including a reading that lands exactly
    at the deadline (the CPU check runs before the timeout check).

    Raises:
        CpuWaitTimeout: when *timeout* elapses with CPU still at or above
            *threshold* (bounded-wait philosophy — never an unbounded park).

    A *threshold* above 100 disables the gate (host CPU usage is reported on
    a 0–100 scale, so no reading can reach it): the wait returns immediately
    without sampling — the explicit escape hatch for callers that must not
    pay the sampling window.

    A sampler that raises (e.g. psutil missing) is treated as "usage
    unknown": the wait warns once through *emit* and proceeds, so a broken
    measurement degrades the gate to a no-op instead of blocking runs.
    """
    if threshold > 100.0:
        return 0.0

    if sampler is None:
        try:
            sampler = make_psutil_sampler(sample_interval)
        except ImportError:
            sampler = None  # fail open: warn-and-proceed on first check

    start = monotonic()
    last_beat: float | None = None
    sampler_broken = False

    while True:
        elapsed = monotonic() - start

        cpu = 0.0
        if sampler is not None and not sampler_broken:
            try:
                cpu = float(sampler())
            except Exception:  # noqa: BLE001 - best-effort measurement
                sampler_broken = True
                emit(
                    "Warning: CPU sampling unavailable; "
                    "proceeding without the CPU gate"
                )

        if cpu < threshold:
            return elapsed
        if elapsed >= timeout:
            raise CpuWaitTimeout(
                f"CPU usage still >= {threshold:g}% after {timeout:g}s; "
                f"raise {WAIT_TIMEOUT_ENV} to wait longer or lower "
                f"{THRESHOLD_ENV}."
            )

        if last_beat is None or elapsed - last_beat >= heartbeat_interval:
            emit(message.format(minutes=int(elapsed // 60)))
            last_beat = elapsed

        remaining = timeout - elapsed
        sleep(min(heartbeat_interval, remaining))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wait_for_cpu.py",
        description="Block until host CPU usage drops below a threshold, "
                    "with a progress heartbeat (SA-0MXIV59PR008683O).",
        epilog="Exit codes: 0 proceeded, 1 timeout, 2 usage error.\n"
               f"Defaults: threshold {THRESHOLD_ENV} env (default "
               f"{DEFAULT_CPU_THRESHOLD:g}%), bound {WAIT_TIMEOUT_ENV} env "
               f"(default {DEFAULT_WAIT_TIMEOUT:g}s).",
    )
    parser.add_argument("--threshold", type=float, default=None,
                        help=f"CPU-usage percent threshold (default: "
                             f"{THRESHOLD_ENV} env or {DEFAULT_CPU_THRESHOLD:g})")
    parser.add_argument("--timeout", type=float, default=None,
                        help=f"bounded wait in seconds (default: "
                             f"{WAIT_TIMEOUT_ENV} env or {DEFAULT_WAIT_TIMEOUT:g})")
    parser.add_argument("--interval", type=float, default=HEARTBEAT_INTERVAL,
                        help=f"heartbeat cadence in seconds (default "
                             f"{HEARTBEAT_INTERVAL:g})")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.interval <= 0:
        print("error: --interval must be positive", file=sys.stderr)
        return EXIT_USAGE
    threshold = (
        args.threshold if args.threshold is not None
        else resolve_cpu_threshold()
    )
    timeout = (
        args.timeout if args.timeout is not None
        else resolve_cpu_wait_timeout()
    )
    if timeout <= 0:
        print("error: timeout must be positive", file=sys.stderr)
        return EXIT_USAGE
    try:
        elapsed = wait_for_cpu(
            threshold=threshold,
            timeout=timeout,
            heartbeat_interval=args.interval,
        )
    except CpuWaitTimeout as exc:
        print(f"timeout: {exc}", file=sys.stderr)
        return EXIT_TIMEOUT
    print(f"cpu available after {elapsed:.1f}s "
          f"(threshold {threshold:g}%)")
    return EXIT_PROCEEDED


if __name__ == "__main__":
    sys.exit(main())