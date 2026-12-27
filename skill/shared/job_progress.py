#!/usr/bin/env python3
"""Shared job-progress protocol: structured progress records for long-running jobs.

(SA-0MXN52K7R004QBU6) Lets any long-running job publish a structured record of
its steps and ETAs so watchers (the Pi extension, scripts, a second session)
can report accurate progress without parsing ad-hoc logs.

A record is a small JSON document with ``schema_version`` (1), ``job_id``,
``session_id``, a human ``message``, an overall ``status``, ordered ``steps``
(each with ``id``, ``label``, ``status``, ``eta_seconds`` and ``eta_source``
where ``eta_source`` is ``job`` or ``extrapolated``), ``started_at``,
``updated_at`` and ``completed_at`` (``None`` until complete).

Guarantees
----------
- **Atomic writes:** every write goes to a temp file in the target directory
  followed by ``os.replace``; a concurrent reader sees the previous record or
  the new one, never a partial file.
- **Graceful reads:** a missing, corrupt or truncated record reads back as
  ``{}`` instead of raising.
- **Session-scoped store:** records live under the store root (default
  ``.worklog/tmp/job-progress/``, overridable with the ``PROGRESS_DIR_ENV``
  environment variable) in a per-session directory, keyed by job id.
- **TTL cleanup:** ``cleanup_stale`` removes records whose last update is
  older than the TTL.

Watcher records
---------------
``register_watcher`` writes a small *``_watcher.json``* record under the same
session-scoped directory naming the job id, markers/log paths, timeout, start
time and progress-record path, so the in-session Pi extension knows a wait is
active for its session and where to read progress. ``read_watcher`` returns it
(``{}`` when absent) and ``remove_watcher`` deletes it when the wait ends.
Watcher records are excluded from ``cleanup_stale`` (they are lifecycle-managed
by the waiter, never aged out mid-wait).

CLI::

    python3 skill/shared/job_progress.py set --job-id J --session-id S --message "starting" --json
    python3 skill/shared/job_progress.py step --job-id J --session-id S --step-id build --label Build --status running --eta-seconds 300 --eta-source job --json
    python3 skill/shared/job_progress.py update --job-id J --session-id S --message "halfway" --json
    python3 skill/shared/job_progress.py complete --job-id J --session-id S --json
    python3 skill/shared/job_progress.py show --job-id J --session-id S --json

Style follows ``skill/shared/wait_for_job.py``: stdlib only, ``main(argv)``
plus ``if __name__ == "__main__"``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

#: Environment variable overriding the progress-store root (tests redirect it).
PROGRESS_DIR_ENV = "WORKLOG_JOB_PROGRESS_DIR"

#: Environment variable carrying the job id for jobs launched under a wait
#: (paired with ``PI_SESSION_ID`` to opt a job into progress publishing).
JOB_ID_ENV = "WORKLOG_JOB_ID"

#: Environment variable carrying the launching Pi session id.
SESSION_ID_ENV = "PI_SESSION_ID"

#: Record schema version.
SCHEMA_VERSION = 1

#: Allowed per-step (and overall) statuses.
STEP_STATUSES = ("pending", "running", "done", "failed")
#: Allowed ETA provenance values.
ETA_SOURCES = ("job", "extrapolated")

#: Exit codes for the CLI.
EXIT_OK = 0
EXIT_USAGE = 2

#: Default store root relative to the repository root.
DEFAULT_STORE_RELATIVE = Path(".worklog") / "tmp" / "job-progress"

#: Watcher-record filename within a session-scoped directory. Cannot collide
#: with a progress-record filename because ``_safe_name`` never yields a
#: leading underscore (it strips leading ``._``).
WATCHER_FILENAME = "_watcher.json"

#: Repo root (this file lives at <repo>/skill/shared/job_progress.py).
_REPO_ROOT = Path(__file__).resolve().parents[2]

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def utc_now() -> str:
    """RFC3339-ish UTC timestamp used for ``started_at``/``updated_at``/``completed_at``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def progress_store_root(env: Optional[dict] = None) -> Path:
    """Resolve the progress-store root (env override, else the repo default)."""
    source = os.environ if env is None else env
    override = source.get(PROGRESS_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return _REPO_ROOT / DEFAULT_STORE_RELATIVE


def linkage_from_env(env: Optional[dict] = None) -> Optional[tuple[str, str]]:
    """Return ``(job_id, session_id)`` when the wait/linkage env is complete.

    Publishing is opt-in: both ``WORKLOG_JOB_ID`` and ``PI_SESSION_ID`` must be
    non-empty (the pair a launcher exports for a job it waits on). A standalone
    run returns ``None`` so it publishes nothing.
    """
    source = os.environ if env is None else env
    job_id = str(source.get(JOB_ID_ENV, "") or "").strip()
    session_id = str(source.get(SESSION_ID_ENV, "") or "").strip()
    if not job_id or not session_id:
        return None
    return job_id, session_id


def _safe_name(value: str) -> str:
    """Filesystem-safe form of an id (keeps ids readable, blocks path tricks)."""
    cleaned = _UNSAFE.sub("_", str(value)).strip("._") or "_empty_"
    return cleaned[:120]


def _record_path(job_id: str, session_id: str, env: Optional[dict] = None) -> Path:
    """Path of the JSON record for a job within its session-scoped directory."""
    root = progress_store_root(env)
    return root / _safe_name(session_id) / f"{_safe_name(job_id)}.json"


def record_path(job_id: str, session_id: str, env: Optional[dict] = None) -> Path:
    """Public path of the progress record for *job_id* in *session_id*."""
    return _record_path(job_id, session_id, env)


def watcher_path(session_id: str, env: Optional[dict] = None) -> Path:
    """Path of the watcher record for *session_id* (session-scoped directory)."""
    root = progress_store_root(env)
    return root / _safe_name(session_id) / WATCHER_FILENAME


@dataclass
class ProgressRecord:
    """In-memory shape of a progress record; free functions work with dicts."""

    schema_version: int = SCHEMA_VERSION
    job_id: str = ""
    session_id: str = ""
    message: str = ""
    status: str = "running"
    steps: list = field(default_factory=list)
    started_at: str = ""
    updated_at: str = ""
    completed_at: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "job_id": self.job_id,
            "session_id": self.session_id,
            "message": self.message,
            "status": self.status,
            "steps": [dict(step) for step in self.steps],
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }


def _normalise_step(step: dict) -> dict:
    """Fill defaults on a caller-supplied step dict."""
    step_id = str(step.get("id", "")).strip()
    if not step_id:
        raise ValueError("step requires a non-empty 'id'")
    return {
        "id": step_id,
        "label": str(step.get("label") or step_id),
        "status": step.get("status") or "pending",
        "eta_seconds": step.get("eta_seconds"),
        "eta_source": step.get("eta_source"),
    }


def _validate_status(status: str, field: str = "status") -> str:
    if status not in STEP_STATUSES:
        raise ValueError(f"{field} must be one of {STEP_STATUSES}, got {status!r}")
    return status


def _validate_eta_source(eta_source: Optional[str]) -> Optional[str]:
    if eta_source is not None and eta_source not in ETA_SOURCES:
        raise ValueError(
            f"eta_source must be one of {ETA_SOURCES}, got {eta_source!r}"
        )
    return eta_source


def _atomic_write(path: Path, record: dict) -> None:
    """Write *record* atomically: temp file in the target dir + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(record, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def create(
    job_id: str,
    session_id: str,
    *,
    message: str = "",
    steps: Optional[list] = None,
    env: Optional[dict] = None,
) -> dict:
    """Create a progress record (status ``running``) and return it."""
    now = utc_now()
    record = ProgressRecord(
        job_id=str(job_id),
        session_id=str(session_id),
        message=message,
        status="running",
        steps=[_normalise_step(s) for s in (steps or [])],
        started_at=now,
        updated_at=now,
    )
    data = record.to_dict()
    _atomic_write(_record_path(job_id, session_id, env), data)
    return data


def read(job_id: str, session_id: str, env: Optional[dict] = None) -> dict:
    """Return the record, or ``{}`` when missing/corrupt/truncated."""
    path = _record_path(job_id, session_id, env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _mutate(
    job_id: str,
    session_id: str,
    mutate,
    env: Optional[dict] = None,
) -> dict:
    """Read-modify-write helper: upserts a record when none exists yet."""
    record = read(job_id, session_id, env)
    if not record:
        record = create(job_id, session_id, env=env)
    record.setdefault("schema_version", SCHEMA_VERSION)
    record.setdefault("steps", [])
    mutate(record)
    record["updated_at"] = utc_now()
    _atomic_write(_record_path(job_id, session_id, env), record)
    return record


def update(
    job_id: str,
    session_id: str,
    *,
    message: Optional[str] = None,
    status: Optional[str] = None,
    steps: Optional[list] = None,
    env: Optional[dict] = None,
) -> dict:
    """Update the named fields of a record, refreshing ``updated_at``."""
    if status is not None:
        _validate_status(status)

    def mutate(record: dict) -> None:
        if message is not None:
            record["message"] = message
        if status is not None:
            record["status"] = status
        if steps is not None:
            record["steps"] = [_normalise_step(s) for s in steps]

    return _mutate(job_id, session_id, mutate, env)


def step(
    job_id: str,
    session_id: str,
    step_id: str,
    *,
    label: Optional[str] = None,
    status: Optional[str] = None,
    eta_seconds: Optional[float] = None,
    eta_source: Optional[str] = None,
    env: Optional[dict] = None,
) -> dict:
    """Update (or add) a step in the record."""
    if status is not None:
        _validate_status(status)
    _validate_eta_source(eta_source)

    def mutate(record: dict) -> None:
        steps = record.setdefault("steps", [])
        target = None
        for existing in steps:
            if existing.get("id") == step_id:
                target = existing
                break
        if target is None:
            target = {"id": step_id, "label": label or step_id, "status": "pending",
                      "eta_seconds": None, "eta_source": None}
            steps.append(target)
        if label is not None:
            target["label"] = label
        if status is not None:
            target["status"] = status
        if eta_seconds is not None:
            target["eta_seconds"] = eta_seconds
        if eta_source is not None:
            target["eta_source"] = eta_source

    return _mutate(job_id, session_id, mutate, env)


def complete(
    job_id: str,
    session_id: str,
    *,
    status: str = "completed",
    message: Optional[str] = None,
    env: Optional[dict] = None,
) -> dict:
    """Mark a record terminal and set ``completed_at``."""
    if status not in ("completed",) and status not in STEP_STATUSES:
        raise ValueError(
            f"complete status must be 'completed' or one of {STEP_STATUSES}, got {status!r}"
        )

    def mutate(record: dict) -> None:
        record["status"] = status
        record["completed_at"] = utc_now()
        if message is not None:
            record["message"] = message

    return _mutate(job_id, session_id, mutate, env)


def cleanup_stale(max_age_seconds: float, env: Optional[dict] = None) -> list:
    """Remove records last updated more than *max_age_seconds* ago.

    Returns the removed job ids. Age is judged by the record's ``updated_at``
    timestamp, falling back to the file mtime for corrupt/partial records.
    """
    root = progress_store_root(env)
    now = time.time()
    removed: list = []
    for path in sorted(root.rglob("*.json")) if root.is_dir() else []:
        if path.name == WATCHER_FILENAME:
            # Watcher records are lifecycle-managed by the waiter — never age
            # one out mid-wait (its absence would stop in-session updates).
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not an object")
            job_id = str(data.get("job_id") or path.stem)
            updated_at = _parse_iso(str(data.get("updated_at") or ""))
            if updated_at is None:
                updated_at = path.stat().st_mtime
        except (OSError, ValueError):
            # Corrupt records cannot be aged by timestamp — use mtime only.
            try:
                updated_at = path.stat().st_mtime
                job_id = path.stem
            except OSError:
                continue
        if (now - updated_at) > max_age_seconds:
            try:
                path.unlink()
                removed.append(job_id)
            except OSError:
                continue
    return removed


def _parse_iso(value: str) -> Optional[float]:
    """Parse an ISO timestamp to epoch seconds (``None`` when unparseable)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Watcher records (SA-0MXN52VIY0065RDP)
# ---------------------------------------------------------------------------


def register_watcher(
    job_id: str,
    session_id: str,
    *,
    markers: Optional[list] = None,
    logs: Optional[list] = None,
    timeout: Optional[float] = None,
    progress_path: Optional[str] = None,
    message: str = "",
    env: Optional[dict] = None,
) -> dict:
    """Write the watcher record for *session_id* and return it.

    Names the *job_id*, markers/log paths, *timeout*, start time and the
    progress-record path so the in-session Pi extension can inject updates.
    Written atomically under the session-scoped store directory.
    """
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "watcher",
        "job_id": str(job_id),
        "session_id": str(session_id),
        "message": message,
        "markers": [str(m) for m in (markers or [])],
        "logs": [str(p) for p in (logs or [])],
        "timeout": timeout,
        "started_at": utc_now(),
        "progress_path": str(progress_path) if progress_path is not None else None,
    }
    _atomic_write(watcher_path(session_id, env), record)
    return record


def read_watcher(session_id: str, env: Optional[dict] = None) -> dict:
    """Return the watcher record for *session_id*, or ``{}`` when absent/corrupt."""
    path = watcher_path(session_id, env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remove_watcher(session_id: str, env: Optional[dict] = None) -> bool:
    """Remove the watcher record for *session_id*; returns whether one existed."""
    try:
        watcher_path(session_id, env).unlink()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job_progress.py",
        description="Publish and inspect structured job-progress records.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--job-id", required=True, help="Job identifier.")
        p.add_argument("--session-id", required=True, help="Session identifier.")
        p.add_argument("--json", action="store_true", help="Print the record as JSON.")

    p_set = sub.add_parser("set", help="Create the record for a job.")
    add_common(p_set)
    p_set.add_argument("--message", default="", help="Human-readable status message.")

    p_update = sub.add_parser("update", help="Update message/status of a record.")
    add_common(p_update)
    p_update.add_argument("--message", default=None, help="New message.")
    p_update.add_argument("--status", default=None, help="New overall status.")

    p_step = sub.add_parser("step", help="Update or add a step.")
    add_common(p_step)
    p_step.add_argument("--step-id", required=True, help="Step identifier.")
    p_step.add_argument("--label", default=None, help="Human-readable step label.")
    p_step.add_argument("--status", default=None, help="Step status.")
    p_step.add_argument("--eta-seconds", type=float, default=None, dest="eta_seconds",
                        help="Estimated remaining seconds for the step.")
    p_step.add_argument("--eta-source", default=None, dest="eta_source",
                        help="ETA provenance: job or extrapolated.")

    p_complete = sub.add_parser("complete", help="Mark the record terminal.")
    add_common(p_complete)
    p_complete.add_argument("--status", default="completed",
                            help="Terminal status (default: completed).")
    p_complete.add_argument("--message", default=None, help="Final message.")

    p_show = sub.add_parser("show", help="Print the record ({} when missing).")
    add_common(p_show)

    return parser


def _human_summary(record: dict) -> str:
    if not record:
        return "(no record)"
    steps = record.get("steps", [])
    done = sum(1 for s in steps if s.get("status") == "done")
    return (
        f"[{record.get('status', '?')}] {record.get('job_id', '?')} — "
        f"{record.get('message', '')} ({done}/{len(steps)} steps done, "
        f"updated {record.get('updated_at', '?')})"
    )


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "set":
            record = create(args.job_id, args.session_id, message=args.message)
        elif args.command == "update":
            record = update(
                args.job_id, args.session_id,
                message=args.message, status=args.status,
            )
        elif args.command == "step":
            record = step(
                args.job_id, args.session_id, args.step_id,
                label=args.label, status=args.status,
                eta_seconds=args.eta_seconds, eta_source=args.eta_source,
            )
        elif args.command == "complete":
            record = complete(
                args.job_id, args.session_id,
                status=args.status, message=args.message,
            )
        else:  # show
            record = read(args.job_id, args.session_id)
    except ValueError as exc:
        print(f"job_progress: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.json:
        print(json.dumps(record, indent=2))
    else:
        print(_human_summary(record))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
