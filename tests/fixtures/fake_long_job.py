#!/usr/bin/env python3
"""Fixture: a fake long-running job for end-to-end injection validation.

(SA-0MXN53J74002XITK) Stands in for a real hours-long job (audit, release,
``implement drive``) in the automated end-to-end test: it publishes structured
progress steps through the shared job-progress protocol
(``skill/shared/job_progress.py``) and sleeps between them, so the whole path
— instrumented job → progress record → ``wait_for_job`` watcher record →
extension timer → visible injection → stop on completion — can be exercised in
a couple of seconds instead of hours.

Two modes
---------
- **Instrumented (default).** Each step is published through the protocol with
  an ETA and an ETA provenance (``job`` for the steps the job measures itself,
  ``extrapolated`` for the ones it estimates), so the injected update can be
  asserted to carry all four content elements with distinctly labelled ETAs.
- **Fallback (``--no-instrument``).** Nothing is published: the job only prints
  log lines and sleeps, which is exactly an un-instrumented job. The watcher
  record still names the log, so the extension's deterministic log/state
  fallback path is the only data source available.

Usage::

    # instrumented, short cadence (the e2e test's shape)
    python3 tests/fixtures/fake_long_job.py \
        --job-id fake-job --session-id sess-e2e --cadence 0.05

    # un-instrumented (fallback path)
    python3 tests/fixtures/fake_long_job.py \
        --job-id fake-job --session-id sess-e2e --cadence 0.05 --no-instrument

Progress-store redirection uses the same environment variable as the protocol
and the waiter (``WORKLOG_JOB_PROGRESS_DIR``); ``--store`` is a convenience
alias so a shell one-liner can set both the job and the store.

Exit codes: 0 completed, 2 usage error.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHARED = _REPO_ROOT / "skill" / "shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import job_progress  # noqa: E402  (path set up above)

#: Step plan for the fake job: (id, label, eta_seconds, eta_source).
#: The first steps are job-measured (``job``), the later ones estimated
#: (``extrapolated``), so a rendered update shows both provenance labels.
STEP_PLAN = (
    ("prepare", "Prepare workspace", 10, "job"),
    ("build", "Build packages", 20, "job"),
    ("test", "Run test suite", 30, "extrapolated"),
    ("package", "Package release", 40, "extrapolated"),
)

#: Default sleep between published steps (seconds). Shortened by tests.
DEFAULT_CADENCE = 0.05

#: Exit codes.
EXIT_OK = 0
EXIT_USAGE = 2


def say(line: str) -> None:
    """Print one log line immediately (un-buffered for log tailing)."""
    print(line, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fake_long_job.py",
        description="Fake long-running job fixture: publishes progress steps and "
                    "sleeps between them (SA-0MXN53J74002XITK).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Instrumented by default; --no-instrument leaves the job un-instrumented "
               "so only the fallback (log/state-derived) path has data.",
    )
    parser.add_argument("--job-id", default="fake-long-job",
                        help="Job identifier published through the protocol.")
    parser.add_argument("--session-id", default="",
                        help="Session identifier the record is keyed by "
                             "(default: $PI_SESSION_ID).")
    parser.add_argument("--cadence", type=float, default=DEFAULT_CADENCE,
                        help=f"Sleep between published steps in seconds "
                             f"(default {DEFAULT_CADENCE}).")
    parser.add_argument("--steps", type=int, default=0,
                        help="Stop after this many steps (0 = all of them). "
                             "Lets a test cut the run short.")
    parser.add_argument("--store", default="",
                        help="Progress-store root (alias for "
                             f"{job_progress.PROGRESS_DIR_ENV}).")
    parser.add_argument("--no-instrument", action="store_true", dest="no_instrument",
                        help="Publish nothing: log lines only (un-instrumented job, "
                             "fallback path).")
    return parser


def resolve_session_id(args, env) -> str:
    return str(args.session_id or env.get("PI_SESSION_ID") or "").strip()


def run(args, env) -> int:
    session_id = resolve_session_id(args, env)
    if args.cadence < 0:
        print("fake_long_job: --cadence must not be negative", file=sys.stderr)
        return EXIT_USAGE
    if not session_id and not args.no_instrument:
        print("fake_long_job: --session-id (or $PI_SESSION_ID) is required unless "
              "--no-instrument is set", file=sys.stderr)
        return EXIT_USAGE

    steps = STEP_PLAN if args.steps <= 0 else STEP_PLAN[: args.steps]
    instrumented = not args.no_instrument
    total_eta = sum(step[2] for step in steps)

    say(f"fake_long_job: starting {args.job_id} "
        f"({len(steps)} steps, total ETA {total_eta}s)")

    if instrumented:
        job_progress.create(
            args.job_id,
            session_id,
            message=f"fake job {args.job_id} running",
            steps=[
                {"id": step_id, "label": label, "status": "pending",
                 "eta_seconds": eta, "eta_source": source}
                for step_id, label, eta, source in steps
            ],
            env=env,
        )

    for index, (step_id, label, eta, source) in enumerate(steps):
        say(f"fake_long_job: {step_id} started ({label})")
        if instrumented:
            job_progress.step(
                args.job_id,
                session_id,
                step_id,
                label=label,
                status="running",
                eta_seconds=eta,
                eta_source=source,
                env=env,
            )

        time.sleep(args.cadence)

        say(f"fake_long_job: {step_id} finished")
        if instrumented:
            job_progress.update(
                args.job_id,
                session_id,
                message=f"fake job {args.job_id}: {index + 1}/{len(steps)} steps done",
                env=env,
            )
            job_progress.step(
                args.job_id,
                session_id,
                step_id,
                status="done",
                eta_seconds=0,
                eta_source=source,
                env=env,
            )

    if instrumented:
        job_progress.complete(
            args.job_id, session_id, message=f"fake job {args.job_id} complete",
            env=env,
        )

    say(f"fake_long_job: done ({len(steps)} steps)")
    return EXIT_OK


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    env = dict(os.environ)
    if args.store.strip():
        env[job_progress.PROGRESS_DIR_ENV] = args.store.strip()
    return run(args, env)


if __name__ == "__main__":
    sys.exit(main())
